"""Small Telegram Bot API adapter. Payloads, tokens and Telegram IDs never enter logs."""
from __future__ import annotations

import http.client
import json
import logging
import os
import queue
import re
import secrets
import sqlite3
import ssl
import stat
import threading
import time
import urllib.error
import urllib.request
from contextlib import closing
from dataclasses import dataclass
from html import escape
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

from .cards import classic_caption, with_art

LOG = logging.getLogger(__name__)
MAX_RESPONSE = 8 * 1024 * 1024
LONG_POLL = 15
_API_METHODS = frozenset({
    "getMe", "getUpdates", "getChatAdministrators", "getChatMember",
    "setMyCommands", "setChatMenuButton",
    "answerCallbackQuery", "sendMessage", "sendRichMessage", "sendPhoto", "editMessageText", "editMessageCaption",
})
PRIVATE_COMMANDS = (
    ("start", "Главное меню"),
    ("games", "Мои игры"),
    ("mygift", "Кому я дарю"),
    ("new", "Создать игру"),
    ("cancel", "Отменить ввод"),
    ("privacy", "Какие данные хранит бот"),
)
ASSET_DIR = Path(__file__).resolve().with_name("art")
MAX_BOARD_BYTES = 8 * 1024 * 1024
# Telegram may randomize the next update ID after one week without updates.
CURSOR_TTL = 6 * 24 * 3600


class ConfigurationError(Exception):
    """Exception messages in this module contain no user or credential data."""


class Shutdown(Exception):
    """A service stop interrupted a pending delivery."""


class ApiError(Exception):
    def __init__(self, status: int = 0, retry_after: int = 0, *, reason: str = ""):
        self.status = status
        self.reason = reason
        self.retry_after = retry_after
        super().__init__(f"Telegram API: {status or 'соединение недоступно'}")


def _compat_reason(doc: dict, status: int) -> str:
    """Only keep local categories. Telegram diagnostics can include private content."""
    if doc.get("ok") is not False or doc.get("error_code") != status:
        return ""
    description = doc.get("description")
    if not isinstance(description, str):
        return ""
    detail = description[:512].lower().removeprefix("bad request: ").strip()
    if status == 404 and detail in {"not found", "method not found"}:
        return "missing_method"
    if status in {400, 403} and detail.removeprefix("forbidden: ") in {
        "chat_send_photos_forbidden", "chat_send_media_forbidden",
        "not enough rights to send photos to the chat", "not enough rights to send photos",
        "not enough rights to send media messages to the chat",
        "not enough rights to send media messages", "not enough rights to send media in the chat",
        "photo_invalid_dimensions", "photo_ext_invalid", "image_process_failed",
        "photo_content_type_invalid", "file must be non-empty", "file is too big",
        "wrong file identifier/http url specified", "wrong remote file identifier specified", "failed to get input file",
    }:
        return "invalid_media"
    if status in {400, 403} and detail.removeprefix("forbidden: ") in {
        "rich_message_not_allowed", "rich_messages_unsupported", "rich messages are not supported",
        "not enough rights to send rich messages to the chat",
    }:
        return "unsupported_rich"
    if status != 400:
        return ""
    if detail in {"media_caption_too_long", "message caption is too long", "caption is too long"}:
        return "invalid_caption"
    if detail in {"rich_message_invalid", "rich message is invalid"}:
        return "invalid_format"
    if detail.startswith("message is not modified"):
        return "not_modified"
    if detail in {"message to edit not found", "message can't be edited"}:
        return "not_editable"
    if detail == "message text is empty" or detail.startswith((
        "can't parse entities", "can't parse rich message", "can't parse rich text",
        "can't parse html", "can't parse field \"rich_message\"",
        "unsupported start tag", "unsupported rich message format",
    )):
        return "invalid_format"
    return ""


@dataclass(frozen=True)
class _Photo:
    ext: str
    mime: str
    content: bytes


def _board_photo(path: Path) -> _Photo | None:
    """Only bundled, local still images; paths, filenames and bytes never go into logs."""
    if not isinstance(path, Path):
        raise ValueError("Для иллюстрации нужен файл из комплекта бота.")
    resolved = path.resolve()
    if resolved.parent != ASSET_DIR.resolve() or resolved.name not in {
        "invite.jpg", "letter.jpg", "plan.jpg", "wish.jpg"
    }:
        raise ValueError("Для карточки можно использовать только иллюстрацию из комплекта бота.")
    # If a packaging mistake left us without artwork, the complete textual card
    # still works. Never upload directories, devices or undetected file formats.
    try:
        info = resolved.stat()
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_BOARD_BYTES:
            return None
        return _read_board(resolved, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino)
    except OSError:
        return None


@lru_cache(maxsize=4)
def _read_board(path: Path, size: int, modified: int, changed: int, inode: int) -> _Photo | None:
    # Cache only the four validated public package illustrations, never requests
    # or user data. File metadata invalidates the entry after an artwork update.
    with path.open("rb") as stream:
        content = stream.read(size + 1)
    if len(content) != size:
        return None
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return _Photo("png", "image/png", content)
    if content.startswith(b"\xff\xd8\xff"):
        return _Photo("jpg", "image/jpeg", content)
    return None


def _multipart(data: dict, photo: _Photo, *, classic: bool = False) -> tuple[bytes, str]:
    # Field names are fixed by the adapter. All structured Telegram parameters
    # must be JSON in form parts, not Python reprs, urlencoded values, or nested files.
    boundary = "santa-" + secrets.token_hex(24)
    start = b"--" + boundary.encode("ascii")
    chunks: list[bytes] = []
    for name, value in data.items():
        wire = value if isinstance(value, str) else json.dumps(
            value, ensure_ascii=False, separators=(",", ":"))
        chunks.extend((start, f'Content-Disposition: form-data; name="{name}"'.encode("ascii"),
                       b"", wire.encode("utf-8")))
    file_field = "photo" if classic else "board_file"
    chunks.extend((start,
                   f'Content-Disposition: form-data; name="{file_field}"; filename="board.{photo.ext}"'.encode("ascii"),
                   f"Content-Type: {photo.mime}".encode("ascii"), b"", photo.content, start + b"--", b""))
    return b"\r\n".join(chunks), f"multipart/form-data; boundary={boundary}"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _PersistentHttps:
    """One verified HTTPS connection per worker; no redirects or cross-thread reuse."""

    def __init__(self):
        self._local = threading.local()
        self._context = ssl.create_default_context()

    def request(self, path, body, content_type, timeout):
        session = getattr(self._local, "session", None)
        last = getattr(self._local, "last", 0.0)
        if session is not None and time.monotonic() - last > 12:
            session.close()
            session = None
        if session is None:
            session = self._local.session = http.client.HTTPSConnection(
                "api.telegram.org", timeout=timeout, context=self._context)
        session.timeout = timeout
        if session.sock is not None:
            session.sock.settimeout(timeout)
        try:
            session.request("POST", path, body,
                            {"Content-Type": content_type, "User-Agent": "SecretSanta/1"})
            with closing(session.getresponse()) as reply:
                raw = reply.read(MAX_RESPONSE + 1)
                if len(raw) > MAX_RESPONSE:
                    session.close()
                self._local.last = time.monotonic()
                return reply.status, raw
        except (OSError, http.client.HTTPException):
            session.close()
            self._local.session = None
            raise


class TelegramClient:
    def __init__(self, token: str, *, opener=None, wait=None):
        if not re.fullmatch(r"[1-9][0-9]{0,19}:[A-Za-z0-9_-]{20,128}", token):
            raise ConfigurationError("Задайте BOT_TOKEN, полученный в BotFather.")
        self.__base = f"https://api.telegram.org/bot{token}/"
        self._photo_mode = os.getenv("SANTA_PHOTO_MODE", "native").strip().lower() or "native"
        if self._photo_mode not in {"native", "classic"}:
            raise ConfigurationError("SANTA_PHOTO_MODE: выберите native или classic.")
        proxies = urllib.request.getproxies()
        self._direct = _PersistentHttps() if opener is None and (not proxies.get("https") or
                       urllib.request.proxy_bypass("api.telegram.org")) else None
        self._opener = opener or urllib.request.build_opener(_NoRedirect())
        self._wait = wait
        self._ack_queue = None
        self._art_ids: dict[str, tuple[_Photo, str]] = {}
        self.bot_id: int | None = None

    def _call(self, method, data, timeout=15, *, photo: _Photo | None = None):
        # The token-bearing HTTPS route is fixed; only shipped method names
        # can become its suffix. No external API root or redirect is accepted.
        if method not in _API_METHODS:
            raise ValueError("Этот метод не входит в список разрешённых запросов бота.")
        if photo is None:
            body, content_type = json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json"
        else:
            body, content_type = _multipart(data, photo, classic=(method == "sendPhoto"))
        req = urllib.request.Request(
            self.__base + method, method="POST",
            data=body,
            headers={"Content-Type": content_type, "User-Agent": "SecretSanta/1"},
        )
        status, raw = 0, b""
        started = time.monotonic()
        try:
            if self._direct is not None:
                status, raw = self._direct.request(req.selector, body, content_type, timeout)
            else:
                try:
                    reply = self._opener.open(req, timeout=timeout)
                except urllib.error.HTTPError as error:
                    reply = error
                with closing(reply):
                    status = reply.getcode()
                    raw = reply.read(MAX_RESPONSE + 1)
        except (OSError, http.client.HTTPException):
            # URLError / reason / request URL may contain credentials.
            raise ApiError() from None
        finally:
            elapsed = time.monotonic() - started
            if (method != "getUpdates" and elapsed >= .35) or status == 0 or status >= 400:
                LOG.info("Telegram %s status=%d elapsed_ms=%d", method, status, elapsed * 1000)
        if len(raw) > MAX_RESPONSE:
            raise ApiError(status if status >= 400 else 502)
        try:
            doc = json.loads(raw)
        except (UnicodeError, ValueError, RecursionError):
            doc = None
        if isinstance(doc, dict):
            if status == 200 and doc.get("ok") is True and "result" in doc:
                return doc["result"]
            # The HTTP status wins for errors; a proxy response mustn't override it.
            code = doc.get("error_code") if status == 200 else status
            params = doc.get("parameters")
            wait = params.get("retry_after") if isinstance(params, dict) else None
            if type(code) is int and 400 <= code <= 599:
                raise ApiError(code, wait if type(wait) is int and wait > 0 else 0,
                               reason=_compat_reason(doc, code))
        raise ApiError(status if 300 <= status <= 599 else 502)

    def _deliver(self, method, data):
        return self._rich_request(method, data, once=False)

    def get_me(self) -> dict:
        me = self._call("getMe", {})
        if not (isinstance(me, dict) and me.get("is_bot") is True
                and type(me.get("id")) is int and me["id"] > 0
                and isinstance(me.get("username"), str)
                and re.fullmatch(r"[A-Za-z0-9_]{5,32}", me["username"])):
            raise ConfigurationError("Telegram не подтвердил профиль бота.")
        self.bot_id = me["id"]
        return me

    def register_private_menu(self, stopped: Callable[[], bool]) -> None:
        """Publish the native menu for private chats, without replacing group commands."""
        for method, payload in (
            ("setMyCommands", {"scope": {"type": "all_private_chats"}, "commands": [
                {"command": name, "description": label} for name, label in PRIVATE_COMMANDS]}),
            ("setChatMenuButton", {"menu_button": {"type": "commands"}}),
        ):
            if stopped():
                return
            try:
                self._call(method, payload, timeout=4)
            except ApiError as error:
                LOG.warning("Не удалось обновить меню команд (%s, Telegram %s).", method, error.status)
                return

    def updates(self, offset: int | None) -> list:
        args = {"timeout": LONG_POLL, "limit": 100,
                "allowed_updates": ["message", "callback_query", "my_chat_member"]}
        if offset is not None:
            args["offset"] = offset
        items = self._call("getUpdates", args, timeout=LONG_POLL + 12)
        if not isinstance(items, list):
            raise ApiError(502)
        return items

    @staticmethod
    def _group_id(value) -> bool:
        return type(value) is int and -(2**52) < value < 0

    @staticmethod
    def _user_id(value) -> bool:
        return type(value) is int and 0 < value < 2**52

    def group_admins(self, group_id: int) -> set[int]:
        """Only verified humans with current administrator/creator status."""
        if not self._group_id(group_id):
            return set()
        try:
            rows = self._call("getChatAdministrators", {"chat_id": group_id})
        except ApiError:
            return set()
        if not isinstance(rows, list):
            return set()
        admins = set()
        for row in rows:
            if not isinstance(row, dict) or row.get("status") not in ("creator", "administrator"):
                continue
            user = row.get("user")
            if (isinstance(user, dict) and user.get("is_bot") is False
                    and self._user_id(user.get("id"))):
                admins.add(user["id"])
        return admins

    def _chat_member(self, group_id: int, user_id: int):
        if not self._group_id(group_id) or not self._user_id(user_id):
            return {}
        try:
            row = self._call("getChatMember", {"chat_id": group_id, "user_id": user_id})
        except ApiError:
            return {}
        user = row.get("user") if isinstance(row, dict) else None
        if not (isinstance(user, dict) and self._user_id(user.get("id")) and user["id"] == user_id):
            return {}
        return row

    def is_bot_group_admin(self, group_id: int) -> bool:
        row = self._chat_member(group_id, self.bot_id)
        return (row.get("user", {}).get("is_bot") is True
                and row.get("status") in ("administrator", "creator"))

    def is_member(self, group_id: int, user_id: int) -> bool:
        row = self._chat_member(group_id, user_id)
        if row.get("user", {}).get("is_bot") is not False:
            return False
        return row.get("status") in ("creator", "administrator", "member") or (
            row.get("status") == "restricted" and row.get("is_member") is True
        )

    @staticmethod
    def _message(chat_id: int, text: str, keyboard: list | None, protect: bool) -> dict:
        data: dict[str, Any] = {"chat_id": chat_id, "text": text,
                                "link_preview_options": {"is_disabled": True}}
        if keyboard:
            data["reply_markup"] = {"inline_keyboard": keyboard}
        if protect:
            data["protect_content"] = True
        return data

    def _rich_request(self, method: str, data: dict, once: bool, *, photo: _Photo | None = None):
        # A lost response doesn't establish that Telegram rejected the send.
        # Don't start a second request or change its format in that situation.
        delay = 1
        for attempt in range(3):
            try:
                if photo is not None:
                    return self._call(method, data, photo=photo)
                return self._call(method, data)
            except ApiError as exc:
                # Foreground UI has a finite budget. If Telegram asks for a
                # longer delay, skip instead of retrying early or pinning a lane.
                # Durable assignment delivery uses once=True and its own outbox.
                if (once or exc.status != 429 or self._wait is None
                        or attempt == 2 or exc.retry_after > 60):
                    raise
                delay, interrupted = _retry(exc, delay, self._wait)
                if interrupted:
                    raise Shutdown() from None

    @staticmethod
    def _fallback(text: str) -> dict:
        # Ordinary HTML mode doesn't support the rich tags (h2, p, details...).
        # Work from independent plain copy; never interpret participant text as HTML.
        return {"text": escape(text, quote=False), "parse_mode": "HTML",
                "link_preview_options": {"is_disabled": True}}

    @staticmethod
    def _caption(text: str, short: str | None) -> tuple[str, bool] | None:
        # Count Telegram's UTF-16 units on the *visible* text, before markup.
        # A short alternative is supplied only for screens with a full-text button.
        for is_short, value in ((False, text), (True, short)):
            if isinstance(value, str) and value.strip() and len(value.encode("utf-16-le")) <= 2048:
                return classic_caption(value), is_short
        return None

    def _remember_art(self, path: Path, attachment: _Photo, result) -> None:
        if not isinstance(result, dict):
            return
        sizes = result.get("photo", [])
        rich = result.get("rich_message", {})
        if isinstance(rich, dict):
            for block in rich.get("blocks", []):
                if isinstance(block, dict) and block.get("type") == "photo":
                    sizes = block.get("photo", [])
                    break
        if not isinstance(sizes, list):
            return
        for size in reversed(sizes):
            file_id = size.get("file_id") if isinstance(size, dict) else None
            if isinstance(file_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,512}", file_id):
                self._art_ids[path.stem] = (attachment, file_id)
                return

    def _art_request(self, method, data, once, path, attachment):
        cached = self._art_ids.get(path.stem)
        if cached and cached[0] is attachment:
            fid = cached[1]
            if method == "sendPhoto":
                reuse = dict(data, photo=fid)
            else:
                rich = dict(data["rich_message"], media=[{
                    "id": "board", "media": {"type": "photo", "media": fid}}])
                reuse = dict(data, rich_message=rich)
            try:
                return self._rich_request(method, reuse, once)
            except ApiError as exc:
                if exc.reason != "invalid_media":
                    raise
                self._art_ids.pop(path.stem, None)
        result = self._rich_request(method, data, once, photo=attachment)
        self._remember_art(path, attachment, result)
        return result

    def _rich_card(self, chat_id: int, text: str, html: str, keyboard, *,
                   message_id: int | None, protect: bool, once: bool, photo: Path | None = None,
                   short_caption: str | None = None, short_keyboard: list | None = None):
        if not self._user_id(chat_id) and (protect or once or not self._group_id(chat_id)):
            raise ValueError("Для личной карточки нужен личный чат; у группы должен быть числовой ID.")
        if not isinstance(text, str) or not text.strip() or not isinstance(html, str) or not html.strip():
            raise ValueError("У карточки должны быть заголовок или текст и запасной вариант.")
        data: dict[str, Any] = {"chat_id": chat_id}
        if message_id is not None:
            data["message_id"] = message_id
        if keyboard:
            data["reply_markup"] = {"inline_keyboard": keyboard}
        if protect:
            data["protect_content"] = True
        edit = message_id is not None
        method = "editMessageText" if edit else "sendRichMessage"
        native = {"html": html, "skip_entity_detection": True}

        attachment = _board_photo(photo) if photo is not None else None
        if photo is not None and attachment is None:
            LOG.info("Telegram illustration route: text (unavailable local art)")
        if attachment is not None:
            classic_allowed = True
            if self._photo_mode == "native":
                # Nested native media references a named multipart file. Never
                # inspect client version or infer a missing picture from a timeout.
                illustrated = dict(native, html=with_art(html, photo.stem),
                                   media=[{"id": "board", "media": {"type": "photo",
                                                                    "media": "attach://board_file"}}])
                try:
                    result = self._art_request(method, dict(data, rich_message=illustrated),
                                               once, photo, attachment)
                    LOG.info("Telegram illustration route: native-rich-photo (accepted)")
                    return result
                except ApiError as exc:
                    if exc.reason == "invalid_media":
                        # Photo permission or file/dimensions definitively rejected;
                        # don't retry the very same forbidden/invalid bytes.
                        classic_allowed = False
                    elif exc.reason not in {"missing_method", "invalid_format", "unsupported_rich"}:
                        raise
            if classic_allowed:
                chosen = self._caption(text, short_caption)
                if chosen is not None:
                    caption, is_short = chosen
                    photo_data = dict(data, caption=caption, parse_mode="HTML")
                    if is_short and short_keyboard is not None:
                        photo_data["reply_markup"] = {"inline_keyboard": short_keyboard}
                    try:
                        result = self._art_request("sendPhoto", photo_data, once, photo, attachment)
                        LOG.info("Telegram illustration route: classic-photo (accepted)")
                        return result
                    except ApiError as exc:
                        if exc.reason not in {"invalid_media", "invalid_format", "invalid_caption"}:
                            raise
                # Don't split an outbox item across network requests or cut wishes
                # off at 1024 units. Every current card fits in one normal message.
                # General large inputs keep native text capacity when available.
                LOG.info("Telegram illustration route: text (photo/caption unavailable)")
                if len(text.encode("utf-16-le")) <= 8192:
                    return self._rich_request("sendMessage", dict(data, **self._fallback(text)), once)
            else:
                LOG.info("Telegram illustration route: rich-text (media rejected)")
        try:
            return self._rich_request(method, dict(data, rich_message=native), once)
        except ApiError as exc:
            if edit and exc.reason == "not_modified":
                return {"message_id": message_id}
            if not (exc.reason in {"invalid_format", "unsupported_rich"} or
                    (not edit and exc.reason == "missing_method")):
                raise
        # A definitive format/method rejection means the first request did not send.
        # Do not change the chat, inline actions or content protection on the retry.
        try:
            return self._rich_request("editMessageText" if edit else "sendMessage",
                                      dict(data, **self._fallback(text)), once)
        except ApiError as exc:
            if edit and exc.reason == "not_modified":
                return {"message_id": message_id}
            raise

    def send_rich(self, chat_id: int, text: str, html: str, keyboard: list | None = None,
                  *, protect: bool = False, once: bool = False, photo: Path | None = None,
                  short_caption: str | None = None, short_keyboard: list | None = None) -> dict:
        """Native card; text is the independent plain alternative, html is trusted markup.

        Public invitations may use a negative group ID. Both protected cards and
        outbox deliveries (once) require a positive private chat ID. Optional photo
        is a reviewed package asset; html must stand on its own without the photo.
        For long photo captions, caller may supply short_caption with a matching
        full-text callback. Without it no user content is truncated.
        """
        return self._rich_card(chat_id, text, html, keyboard, message_id=None,
                               protect=protect, once=once, photo=photo, short_caption=short_caption,
                               short_keyboard=short_keyboard)

    def edit_rich(self, chat_id: int, message_id: int, text: str, html: str,
                  keyboard: list | None = None) -> dict:
        """Replace an existing navigation card, never send a new one on edit failure.

        Private reveals belong in separately sent messages, not in this method.
        Editing a message does not change its original copying restrictions.
        """
        if type(message_id) is not int or message_id <= 0:
            raise ValueError("Некорректный ID сообщения.")
        return self._rich_card(chat_id, text, html, keyboard, message_id=message_id,
                               protect=False, once=False)

    def update_group_card(self, chat: int, mid: int, kind: str, plain: str, html: str,
                          keyboard: list, photo: Path | None) -> None:
        if not self._group_id(chat):
            raise ValueError("Некорректный адрес групповой карточки.")
        self._update_card(chat, mid, kind, plain, html, keyboard, photo)

    def update_owner_card(self, chat: int, mid: int, kind: str, plain: str, html: str,
                          keyboard: list, photo: Path | None) -> None:
        if not self._user_id(chat):
            raise ValueError("Некорректный адрес личной карточки.")
        self._update_card(chat, mid, kind, plain, html, keyboard, photo)

    def _update_card(self, chat: int, mid: int, kind: str, plain: str, html: str,
                     keyboard: list, photo: Path | None) -> None:
        if type(mid) is not int or mid <= 0:
            raise ValueError("Некорректный ID карточки.")
        data = {"chat_id": chat, "message_id": mid, "reply_markup": {"inline_keyboard": keyboard}}
        method, attachment = "editMessageText", None
        if kind == "photo":
            method = "editMessageCaption"
            data.update(caption=classic_caption(plain), parse_mode="HTML")
        elif kind == "rich":
            native = {"html": html, "skip_entity_detection": True}
            attachment = _board_photo(photo) if photo else None
            if attachment:
                native.update(html=with_art(html, photo.stem), media=[{"id": "board", "media": {
                    "type": "photo", "media": "attach://board_file"}}])
            data["rich_message"] = native
        else:
            data.update(self._fallback(plain))
        try:
            if attachment:
                self._art_request(method, data, True, photo, attachment)
            else:
                self._rich_request(method, data, once=True)
        except ApiError as exc:
            if exc.reason != "not_modified":
                raise

    def send(self, chat_id: int, text: str, keyboard: list | None = None,
             *, protect: bool = False) -> dict:
        if not self._user_id(chat_id):
            raise ValueError("Для отправки нужен личный чат.")
        return self._deliver("sendMessage", self._message(chat_id, text, keyboard, protect))

    def send_once(self, chat_id: int, text: str, keyboard: list | None = None,
                  *, protect: bool = True) -> dict:
        """Private outbox: one network attempt, leaving backoff to the durable queue."""
        if not self._user_id(chat_id):
            raise ValueError("Для отправки нужен личный чат.")
        return self._call("sendMessage", self._message(chat_id, text, keyboard, protect))

    def send_group(self, group_id: int, text: str, keyboard: list | None = None) -> dict:
        """Separate explicit channel for non-secret group responses and invitations."""
        if not self._group_id(group_id):
            raise ValueError("Для команды нужен групповой чат.")
        return self._deliver("sendMessage", self._message(group_id, text, keyboard, False))

    def send_ephemeral_group_setup(self, group_id: int, callback_id: str, text: str, keyboard: list) -> dict:
        """Only the account that pressed the group button can see this reply."""
        if not self._group_id(group_id) or not isinstance(callback_id, str) or not callback_id:
            raise ValueError("Для личного ответа нужна кнопка в группе.")
        data = self._message(group_id, text, keyboard, False)
        data["ephemeral_message_parameters"] = {"callback_query_id": callback_id}
        return self._call("sendMessage", data)

    def start_callback_worker(self, stop) -> threading.Thread:
        """ACKs are a UI hint, not part of processing a click."""
        pending = self._ack_queue = queue.Queue(maxsize=256)

        def run():
            while not stop.is_set():
                try:
                    data = pending.get(timeout=.25)
                except queue.Empty:
                    continue
                self._answer_once(data)

        thread = threading.Thread(target=run, name="telegram-callbacks", daemon=True)
        thread.start()
        return thread

    def _answer_once(self, data: dict) -> None:
        try:
            self._call("answerCallbackQuery", data, timeout=2)
        except ApiError as exc:
            if exc.status not in (400, 403):
                LOG.info("Telegram callback acknowledgement failed status=%d", exc.status)

    def answer(self, callback_id: str, text: str | None = None) -> None:
        data = {"callback_query_id": callback_id}
        if text is not None:
            data["text"] = text
        pending = self._ack_queue
        if pending is None:
            self._answer_once(data)
        else:
            try:
                pending.put_nowait(data)
            except queue.Full:
                LOG.info("Telegram callback acknowledgement queue full")


def bind_database_identity(db_path: Path, bot_id: int) -> None:
    """Bind the whole store, not just the offset, to the verified bot before workers run.

    A populated pre-binding store is adopted only if its historical cursor identifies
    exactly this bot. Refuse ambiguous stores rather than sending old private mail.
    Token rotations keep the same Telegram bot ID.
    """
    if not TelegramClient._user_id(bot_id):
        raise ConfigurationError("Telegram не подтвердил ID бота.")
    mismatch = "Эта база принадлежит другому боту. Выберите отдельный SANTA_DB."
    ambiguous = ("Не удалось подтвердить, какому боту принадлежит старая база. "
                 "Сохраните её копию; выберите отдельный SANTA_DB или бэкап с курсором исходного бота.")
    with closing(sqlite3.connect(db_path, timeout=10)) as db, db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS santa_bot_identity "
                   "(singleton INTEGER PRIMARY KEY CHECK(singleton=1), bot INTEGER NOT NULL CHECK(bot>0))")
        old = db.execute("SELECT bot FROM santa_bot_identity WHERE singleton=1").fetchone()
        if old is not None:
            if old[0] != bot_id:
                raise ConfigurationError(mismatch)
            return
        names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                         "AND name IN ('telegram_poll_cursor','games','dm_ready')")}
        cursors = (db.execute("SELECT bot FROM telegram_poll_cursor LIMIT 2").fetchall()
                   if "telegram_poll_cursor" in names else [])
        if len(cursors) > 1:
            raise ConfigurationError(ambiguous)
        if cursors and cursors[0][0] != bot_id:
            raise ConfigurationError(mismatch)
        if not cursors:
            occupied = (("games" in names and db.execute("SELECT 1 FROM games LIMIT 1").fetchone()) or
                        ("dm_ready" in names and db.execute("SELECT 1 FROM dm_ready LIMIT 1").fetchone()))
            if occupied:
                raise ConfigurationError(ambiguous)
        db.execute("INSERT INTO santa_bot_identity(singleton,bot) VALUES(1,?)", (bot_id,))


class Cursor:
    """Single polling process. Record successful updates; never persist messages."""
    def __init__(self, db_path, bot_id: int):
        self._conn = sqlite3.connect(db_path, timeout=10)
        self._bot = bot_id
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS telegram_poll_cursor "
            "(bot INTEGER PRIMARY KEY, next_id INTEGER NOT NULL, saved INTEGER NOT NULL)"
        )
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS telegram_update_receipts "
            "(bot INTEGER NOT NULL, update_id INTEGER NOT NULL, saved INTEGER NOT NULL, "
            "PRIMARY KEY(bot,update_id))")

    def completed(self):
        with self._conn:
            self._conn.execute("DELETE FROM telegram_update_receipts WHERE bot=? AND saved<=?",
                               (self._bot, int(time.time()) - CURSOR_TTL))
            return {r[0] for r in self._conn.execute(
                "SELECT update_id FROM telegram_update_receipts WHERE bot=?", (self._bot,))}

    def mark_complete(self, ident):
        with self._conn:
            self._conn.execute("INSERT OR REPLACE INTO telegram_update_receipts VALUES (?,?,?)",
                               (self._bot, ident, int(time.time())))

    def get(self) -> int | None:
        row = self._conn.execute(
            "SELECT next_id FROM telegram_poll_cursor WHERE bot=? AND saved>?",
            (self._bot, int(time.time()) - CURSOR_TTL),
        ).fetchone()
        return row[0] if row else None

    def set(self, next_id):
        with self._conn:
            self._conn.execute(
                "INSERT INTO telegram_poll_cursor(bot,next_id,saved) VALUES(?,?,?) "
                "ON CONFLICT(bot) DO UPDATE SET next_id=excluded.next_id, saved=excluded.saved",
                (self._bot, next_id, int(time.time())),
            )
            self._conn.execute("DELETE FROM telegram_update_receipts WHERE bot=? AND update_id<?",
                               (self._bot, next_id))

    def close(self):
        self._conn.close()


def _retry(error: ApiError, delay: int, wait: Callable[[float], bool]) -> tuple[int,bool]:
    if error.status == 409:
        raise ConfigurationError("Остановите другой экземпляр бота или отключите настроенный webhook.") from None
    if error.status in (401, 404):
        raise ConfigurationError("Telegram не принял BOT_TOKEN. Проверьте конфигурацию.") from None
    if error.status not in (0, 408, 429) and not 500 <= error.status < 600:
        raise ConfigurationError(f"Telegram отклонил запрос (код {error.status}).") from None
    seconds = max(delay, error.retry_after if error.status == 429 else 0)
    LOG.warning("Временная ошибка Telegram (%s); повтор через %d с.", error.status, seconds)
    # Event.wait can be interrupted when the service receives SIGTERM.
    return min(delay * 2, 60), wait(seconds)


def identify(client, wait) -> dict | None:
    delay = 1
    while True:
        try:
            return client.get_me()
        except ApiError as error:
            delay, interrupted = _retry(error, delay, wait)
            if interrupted:
                return None


def poll(client, app, cursor: Cursor, *, stopped, wait) -> None:
    """Advance the cursor only after handling or terminal delivery failure.

    One ambiguous send may be repeated after an outage/crash; Telegram has no
    idempotency key for sendMessage. Domain operations must tolerate redelivery.
    Unexpected application/DB failures stop rather than acknowledge the update.
    """
    delay = 1
    while not stopped():
        try:
            offset = cursor.get()
            updates = client.updates(offset)
            for update in updates:
                if stopped():
                    return
                uid = update.get("update_id") if isinstance(update, dict) else None
                if type(uid) is not int or uid < 0:
                    raise ConfigurationError("Получен некорректный update_id.")
                if offset is not None and uid < offset:
                    continue
                began = time.monotonic()
                try:
                    app.handle(update)
                except ApiError as error:
                    if error.status not in (400, 403):
                        raise
                    # A blocked bot, deleted account, etc., must not starve other chats.
                    LOG.warning("Ответ не доставлен: Telegram %d.", error.status)
                finally:
                    took = time.monotonic() - began
                    if took >= .35:
                        update_kind = next((k for k in ("message", "callback_query", "my_chat_member") if k in update), "other")
                        LOG.info("Update %s handler_ms=%d", update_kind, took * 1000)
                offset = uid + 1
                cursor.set(offset)
            delay = 1
        except ApiError as error:
            delay, interrupted = _retry(error, delay, wait)
            if interrupted:
                return
