"""Telegram-independent command and callback handling."""
from __future__ import annotations

import logging
import re
import secrets
import time
import unicodedata
from collections import OrderedDict, deque
from datetime import datetime, timedelta, timezone
from typing import Protocol

from .cards import Card, card
from .store import StoreError
from .telegram import ApiError

LOG = logging.getLogger(__name__)
TOKEN = re.compile(r"[A-Za-z0-9_-]{16,62}\Z")
USERNAME = re.compile(r"[A-Za-z0-9_]{5,32}\Z")
SCHEDULE = re.compile(r"\d{2}\.\d{2}\.\d{4} \d{2}:\d{2}(?: [+-]\d{2}:\d{2})?\Z")
MSK = timezone(timedelta(hours=3))
PAGE = 8
DELIVERY_BATCH = 16
DELIVERY_GAP = 0.1  # At most ten result sends/sec; leaves room for interactive requests.
EXCLUSION_PAGE = 12
ERRORS = {
    "invalid_input": "Проверь данные и попробуй снова.",
    "not_found": "Игра недоступна или ссылка больше не действует.",
    "owner_only": "Это действие доступно только организатору.",
    "draft_unpublished": "Сначала опубликуй приглашение в группу.",
    "game_closed": "Набор закрыт: жеребьёвка уже состоялась.",
    "draw_due": "Время жеребьёвки наступило. Подожди немного и открой игру снова.",
    "too_few": "Для жеребьёвки нужно хотя бы три участника.",
    "not_drawn": "Жеребьёвки ещё не было.",
    "owner_limit": "У тебя уже пять открытых игр. Закрой или удали одну, чтобы начать новую.",
    "group_busy": "Игру уже настраивают. Когда всё будет готово, приглашение появится в группе.",
    "draft_expired": "Время на открытие настроек истекло. Нажми «Стать организатором» в группе ещё раз.",
    "name_taken": "Это имя в игре уже занято. Выбери другое.",
    "game_full": "В этой игре больше нет мест.",
    "owner_cannot_leave": "Организатор не может выйти из игры. Можно удалить её целиком.",
    "impossible_draw": "С этими исключениями нельзя распределить подарки. Убери хотя бы одно исключение или добавь участников.",
    "exclusions_limit": "Исключения поддерживаются в играх до 16 участников.",
}


class Transport(Protocol):
    def send(self, chat_id: int, text: str, keyboard: list[list[dict]] | None = None,
             *, protect: bool = False) -> dict: ...
    def answer(self, callback_id: str, text: str | None = None) -> None: ...
    def send_group(self, chat_id: int, text: str, keyboard: list[list[dict]] | None = None) -> dict: ...
    def send_ephemeral_group_setup(self, chat_id: int, callback_id: str, text: str,
                                   keyboard: list[list[dict]]) -> dict: ...
    def send_once(self, chat_id: int, text: str, keyboard: list[list[dict]] | None = None,
                  *, protect: bool = True) -> dict: ...
    def group_admins(self, chat_id: int) -> set[int]: ...


def button(text: str, action: str, *, style: str | None = None) -> dict[str, str]:
    if len(action.encode()) > 64:
        raise ValueError("callback data is too long")
    return {"text": text, "callback_data": action} | ({"style": style} if style else {})


def clean(value: str, *, multiline: bool = False) -> str:
    """Remove control and direction-changing characters; preserve readable text."""
    text = ''.join(c for c in value if (multiline and c == '\n') or
                   unicodedata.category(c) not in {"Cc", "Cf", "Cs"})
    return text.strip() if multiline else " ".join(text.split())


def local_date(value: str, now: int) -> int:
    if not SCHEDULE.fullmatch(value):
        raise ValueError("invalid format")
    stamped = value + " +03:00" if len(value) == 16 else value
    dt = datetime.strptime(stamped, "%d.%m.%Y %H:%M %z")
    if abs(dt.utcoffset().total_seconds()) > 14 * 3600:
        raise ValueError("invalid timezone")
    epoch = int(dt.timestamp())
    if not now + 60 <= epoch <= now + 366 * 86400:
        raise ValueError("date out of range")
    return epoch


def display_time(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, MSK).strftime("%d.%m.%Y в %H:%M МСК")


def valid_id(value) -> bool:
    return type(value) is int and 0 < value <= (1 << 52) - 1


class BotApp:
    def __init__(self, store, transport: Transport, bot_username: str, *, clock=time.time,
                 delivery_wait=None, monotonic=time.monotonic):
        if not USERNAME.fullmatch(bot_username):
            raise ValueError("invalid bot username")
        self.store = store
        self.transport = transport
        self.username = bot_username
        self.clock = clock
        self.delivery_wait = delivery_wait
        self.monotonic = monotonic
        self.pending: OrderedDict[int, tuple[str, int | str, float, tuple[int, ...], str]] = OrderedDict()
        self.requests: OrderedDict[int, deque[float]] = OrderedDict()
        self._text_cooldown: OrderedDict[int, float] = OrderedDict()
        # Positive entries avoid repeated SQLite writes. Negative entries are
        # only short-lived hints of an authenticated private visit, never authority.
        self._private_seen: OrderedDict[int, bool] = OrderedDict()
        self._menu_anchor: tuple[int, int] | None = None

    def _seen_private(self, uid: int, *, eligible: bool = False) -> None:
        if uid not in self._private_seen:
            self._private_seen[uid] = False
            if len(self._private_seen) > 4096:
                self._private_seen.popitem(last=False)
        self._private_seen.move_to_end(uid)
        if not self._private_seen[uid] and (eligible or self.store.has_memberships(uid)):
            self.store.mark_dm_ready(uid)
            self._private_seen[uid] = True

    def show(self, chat: int, content: Card, keyboard: list[list[dict]] | None = None,
             *, private: bool = False, once: bool = False, edit: bool = False):
        if (private or once) and not valid_id(chat):
            raise ValueError("Для личной карточки нужен личный чат.")
        # Send sensitive cards fresh, never edit an existing navigation card.
        # Private routing is independent of Telegram's copy/forward restriction.
        photo = content.photo if content.photo and content.photo.is_file() else None
        if edit and not photo and not private and not once and self._menu_anchor and self._menu_anchor[0] == chat:
            editor = getattr(self.transport, "edit_rich", None)
            if editor:
                try:
                    updated = editor(chat, self._menu_anchor[1], content.plain, content.html, keyboard)
                    if updated is not False:
                        return updated
                except ApiError as exc:
                    if exc.status != 400 or getattr(exc, "reason", "") != "not_editable":
                        raise
        rich = getattr(self.transport, "send_rich", None)
        if rich:
            artwork = {"photo": photo} if photo else {}
            if photo and content.short_caption:
                artwork.update(short_caption=content.short_caption, short_keyboard=content.short_keyboard)
            return rich(chat, content.plain, content.html, keyboard, once=once, **artwork)
        if chat < 0:
            return self.transport.send_group(chat, content.plain, keyboard)
        if once:
            return self.transport.send_once(chat, content.plain, keyboard, protect=False)
        return self.transport.send(chat, content.plain, keyboard)

    def tick(self) -> None:
        self.store.run_due_draws(int(self.clock()))

    def sync_cards(self) -> None:
        now = int(self.clock())
        if hasattr(self.transport, "update_group_card"):
            for game_id in self.store.stale_group_posts(now):
                self.refresh_group_invite(game_id)
        if hasattr(self.transport, "update_owner_card"):
            for game_id in self.store.pending_owner_cards(now):
                if self.store.claim_owner_card_refresh(game_id):
                    self.refresh_owner_roster(game_id)

    def flush_deliveries(self) -> float | None:
        """Return the next worker delay; idle uses the scheduler's default interval."""
        for _ in range(DELIVERY_BATCH):
            now = int(self.clock())
            delivery = self.store.claim_delivery(now)
            if delivery is None:
                return None
            started = self.monotonic()
            try:
                uid, gid = delivery.user_id, delivery.game_id
                notice = delivery.notice
                if notice is None:
                    content, keyboard = self.gift_card(uid, gid)
                else:
                    # No name or wish in the notification preview. The private
                    # button rechecks membership and reads the current letter.
                    game = self.store.get_game(gid, uid)
                    title = ("Получатель удалил пожелание" if not notice.filled else
                             "Получатель изменил пожелание" if notice.was_filled else
                             "Получатель добавил пожелание")
                    label = "Хочу получить" if notice.field == "wish" else "Лучше не дарить"
                    content = card(title, lead=game.title, note=f"Раздел «{label}»")
                    keyboard = [[button("Открыть письмо", f"gift_full:{gid}", style="primary")]]
                self.show(uid, content, keyboard, once=True)
            except StoreError:
                self.store.finish_delivery(delivery, outcome="permanent")
            except ApiError as exc:
                if exc.status in (400, 403, 404):
                    self.store.finish_delivery(delivery, outcome="permanent")
                else:
                    delay = max(exc.retry_after, min(300, 5 * 2 ** min(delivery.attempt, 6)))
                    self.store.finish_delivery(delivery, outcome="retry", retry_at=int(self.clock()) + delay)
                    if exc.status == 429:
                        # Telegram told us to slow this worker, not just this item.
                        return float(max(1, exc.retry_after))
            else:
                self.store.finish_delivery(delivery, outcome="sent")
            if self.delivery_wait:
                gap = max(0.0, DELIVERY_GAP - (self.monotonic() - started))
                if self.delivery_wait(gap):
                    return None
        return 0.0

    def _allow(self, user_id: int) -> bool:
        now = self.clock()
        queue = self.requests.setdefault(user_id, deque())
        self.requests.move_to_end(user_id)
        if len(self.requests) > 4096:
            self.requests.popitem(last=False)
        while queue and now - queue[0] >= 10:
            queue.popleft()
        if len(queue) >= 12:
            return False
        queue.append(now)
        return True

    def _expect(self, uid: int, mode: str, game_id: int | str = 0, *,
                confirmed_members: tuple[int, ...] = (), nonce: str = "") -> None:
        self.pending[uid] = (mode, game_id, self.clock() + 600, confirmed_members, nonce)
        self.pending.move_to_end(uid)
        if len(self.pending) > 2048:
            self.pending.popitem(last=False)

    def home(self, uid: int) -> None:
        games = self.store.list_games_page(uid, limit=2)
        group = {"text": "Добавить в группу", "url": f"https://t.me/{self.username}?startgroup"}
        help_text = ("Как проходит игра", "Участники вступают и оставляют пожелания. После жеребьёвки бот присылает каждому имя в личку.")
        if games:
            one = games[0] if len(games) == 1 else None
            primary = button("Открыть игру", f"g:{one.id}", style="primary") if one else button("Мои игры", "games:0", style="primary")
            buttons = [[primary], [group, button("Создать в личке", "new")],
                       [button("Конфиденциальность", "privacy")]]
            content = card("🎁 Тайный Санта", lead=one.title if one else "Выбери нужную игру.",
                           artwork="invite", help=help_text)
        else:
            group["style"] = "primary"
            buttons = [[group], [button("Создать в личке", "new")],
                       [button("Конфиденциальность", "privacy")]]
            content = card("🎁 Тайный Санта", artwork="invite",
                           lead="Организуешь обмен подарками? Добавь бота в группу.",
                           note="В приветствии нажми «Стать организатором». Если хочешь участвовать, открой приглашение в группе.",
                           help=help_text)
        self.show(uid, content, buttons, edit=True)

    def preview(self, uid: int, stage: str | None = None) -> None:
        """One-user live-client check using fictional data and no game writes."""
        samples = {
            "invite": card("🎁 Тайный Санта · Новый год дома",
                           lead="После жеребьёвки каждый в личке узнает, кому дарить подарок.",
                           note="Демо: реальная игра не создаётся.", artwork="invite"),
            "plan": card("Новый год дома", lead="Набор открыт · 4 участника",
                         lines=("Бюджет: 1500–2000 ₽", "Вручение: 31.12.2026"),
                         note="Демо панели организатора.", artwork="plan"),
            "wish": card("📝 Твои пожелания", lead="Их увидит только тот, кто дарит тебе.",
                         sections=(("Хочу получить", "Кофе в зёрнах"),
                                   ("Лучше не дарить", "Ароматические свечи")),
                         note="Демо с вымышленными данными.", artwork="wish"),
            "letter": card("✉️ Кому ты даришь: Лера", lead="Новый год дома",
                           lines=("Бюджет: 1500–2000 ₽", "Вручение: 31.12.2026"),
                           sections=(("Что хочет получить", "Кофе в зёрнах"),
                                     ("Что не хочет получить", "Ароматические свечи")),
                           divide=True, note="Вымышленный результат.", artwork="letter"),
        }
        if stage in samples:
            self.show(uid, samples[stage], [[button("К тестовым экранам", "preview")]],
                      private=stage in {"wish", "letter"})
        else:
            self.show(uid, card("Проверка оформления", lead="Все данные вымышлены. Игра и жеребьёвка не запускаются."),
                      [[button("Приглашение", "preview:invite"), button("Организатор", "preview:plan")],
                       [button("Пожелания", "preview:wish"), button("Письмо", "preview:letter", style="primary")]])

    def privacy(self, uid: int) -> None:
        self.transport.send(uid, "Что хранит бот\n\n"
                           "Telegram ID, имя, участие в играх, пожелания и назначения. "
                           "После твоего согласия бот присылает твоё назначение в личку. "
                           "В интерфейсе результат видит только даритель, а организатор видит состав. "
                           "Это не секретный чат: данные хранятся в базе оператора. "
                           "Перед отправкой пожеланий не указывай адрес, телефон или другие личные данные.\n\n"
                           "После жеребьёвки можно добавить, изменить или удалить пожелания. "
                           "Уведомление об этом получит только твой Санта. "
                           "До розыгрыша можно выйти; организатор может удалить всю игру. "
                           "Удаление данных в боте не удаляет уже доставленные сообщения в Telegram.",
                           [[button("Мои игры", "games:0")]])

    def games(self, uid: int, page: int = 0, *, draw_only: bool = False) -> None:
        # Fetch one look-ahead item instead of loading every past exchange.
        page = max(0, page)
        window = self.store.list_games_page(uid, limit=PAGE + 1, offset=page, drawn_only=draw_only)
        if page and not window:
            page = 0
            window = self.store.list_games_page(uid, limit=PAGE + 1, drawn_only=draw_only)
        if draw_only and page == 0:
            if len(window) == 1:
                self.result(uid, window[0].id)
                return
            if not window:
                games = self.store.list_games_page(uid, limit=2)
                if games:
                    keys = [[button("К игре", f"g:{games[0].id}", style="primary")]] if len(games) == 1 else [
                        [button("Мои игры", "games:0", style="primary")]]
                    self.show(uid, card("Имена ещё не распределены",
                                       lead="Бот пришлёт твой результат в личку после жеребьёвки."), keys)
                else:
                    self.show(uid, card("Ты пока не участвуешь",
                                       lead="Открой ссылку из группового чата, чтобы вступить в игру."),
                              [[button("В меню", "home")]])
                return
        visible = window[:PAGE]
        if not visible:
            self.transport.send(uid, "У тебя пока нет игр. Создай свою или открой приглашение.",
                                [[button("Создать игру", "new")], [button("В меню", "home")]])
            return
        keyboard = [[button(g.title, f'{"gift" if draw_only else "g"}:{g.id}')] for g in visible]
        nav = []
        prefix = "mygifts" if draw_only else "games"
        if page > 0:
            nav.append(button("Назад", f"{prefix}:{max(0, page - PAGE)}"))
        if len(window) > PAGE:
            nav.append(button("Дальше", f"{prefix}:{page + PAGE}"))
        if nav:
            keyboard.append(nav)
        keyboard.append([button("В меню", "home")])
        self.show(uid, card("Выбери игру" if draw_only else "Мои игры"), keyboard, edit=True)

    def game(self, uid: int, game_id: int, *, illustrated: bool = True, published: bool = False) -> None:
        g = self.store.get_game(game_id, uid)
        self._seen_private(uid, eligible=True)
        owner = g.owner_id == uid
        if owner and g.publication != "live":
            self.group_draft(uid, g, edit=True)
            return
        content, keys = self.game_card(uid, g, illustrated=illustrated, published=published)
        sent = self.show(uid, content, keys, edit=True)
        if owner and g.group_id is not None and g.state == "open" and content.photo and isinstance(sent, dict):
            mid = sent.get("message_id")
            native = sent.get("rich_message")
            has_board = isinstance(native, dict) and any(isinstance(b, dict) and b.get("type") == "photo"
                                                        for b in native.get("blocks", []))
            if valid_id(mid) and (has_board or sent.get("photo")):
                self.store.remember_owner_card(g.id, uid, mid, "rich" if has_board else "photo")

    def game_card(self, uid: int, g, *, illustrated: bool = True, published: bool = False):
        owner = g.owner_id == uid
        game_id = g.id
        drawn = g.state == "drawn"
        rules = self.store.get_rules(game_id, uid)
        lines = [] if owner and not drawn else [f"Участников: {g.member_count}"]
        if rules.budget:
            lines.append("Бюджет: " + rules.budget)
        if rules.exchange_date:
            lines.append("Вручение: " + self.rule_date(rules.exchange_date))
        when = getattr(g, "draw_at", None) if not drawn else None
        moments = (("Жеребьёвка", when, display_time(when)),) if when else ()
        schedule_label = "Изменить время" if when else "Время жеребьёвки"
        note = ""
        if getattr(g, "schedule_failed", False) and not drawn:
            why = getattr(g, "schedule_failure_reason", None)
            note = "Авторозыгрыш не состоялся. " + ERRORS.get(why, "Проверь участников и исключения.")
        elif not drawn and owner:
            note = ("Для жеребьёвки нужен как минимум ещё один участник." if g.member_count == 2 else
                    "Для старта пригласи ещё двух участников." if g.member_count < 2 else
                    "")
        elif not drawn:
            note = "После жеребьёвки бот пришлёт тебе имя получателя в личку."
        keyboard = []
        if drawn:
            keyboard.append([button("Кому я дарю", f"gift:{g.id}", style="primary")])
        elif owner:
            if g.member_count >= 3:
                keyboard.extend([[button("Начать жеребьёвку", f"confirm:{g.id}", style="primary")],
                                 [button(schedule_label, f"schedule:{g.id}"),
                                  button("Пригласить", f"invite:{g.id}")]])
            else:
                keyboard.extend([[button("Пригласить", f"invite:{g.id}", style="primary")],
                                 [button(schedule_label, f"schedule:{g.id}")]])
            keyboard.append([button("Параметры", f"rules:{g.id}")])
            if getattr(g, "draw_at", None):
                keyboard.append([button("Снять расписание", f"unschedule:{g.id}")])
        if drawn or not owner:
            has_wishes = any(self.store.get_preferences(g.id, uid))
            keyboard.append([button("Мои пожелания" if has_wishes else "Добавить пожелания",
                                    f"wish:{g.id}", style=None if drawn else "primary")])
        if owner:
            if drawn:
                keyboard.append([button("Параметры", f"rules:{g.id}"), button("Мои игры", "games:0")])
            else:
                keyboard.append([button("Пожелания", f"wish:{g.id}"), button("Мои игры", "games:0")])
        elif not drawn:
            keyboard.append([button("Выйти из игры", f"leave_ask:{g.id}"), button("Мои игры", "games:0")])
        else:
            keyboard.append([button("Мои игры", "games:0")])
        if owner and not drawn:
            count = g.member_count
            ending = ("участников" if 11 <= count % 100 <= 14 else
                      "участник" if count % 10 == 1 else "участника" if 2 <= count % 10 <= 4 else "участников")
            lead = f"{'Приглашение опубликовано' if published else 'Набор открыт'} · {count} {ending}"
        else:
            lead = "Имена распределены" if drawn else "Ты в игре"
        return card(g.title, lead=lead, lines=tuple(lines), note=note, moments=moments,
                    **(self.roster(uid, g.id) if owner else {}),
                    artwork="plan" if illustrated and owner and not drawn else ""), keyboard

    def refresh_owner_roster(self, game_id: int) -> None:
        editor = getattr(self.transport, "update_owner_card", None)
        if not editor:
            return
        anchor = self.store.owner_card(game_id)
        if not anchor:
            return
        uid, mid, kind = anchor
        try:
            # The organizer can delete the game between these reads or while rendering.
            game = self.store.get_game(game_id, uid)
            if game.state != "open":
                return
            content, keys = self.game_card(uid, game)
            editor(uid, mid, kind, content.plain, content.html, keys, content.photo)
        except StoreError as exc:
            if exc.code != "not_found":
                raise
            return
        except ApiError as exc:
            LOG.info("Organizer card edit not confirmed: %s", exc.reason)
            if exc.reason != "not_editable":
                self.store.retry_owner_card_refresh(game_id, int(self.clock()) + max(30, exc.retry_after or 0))

    def roster(self, uid: int, game_id: int) -> dict:
        people = self.store.list_wish_statuses(game_id, uid)
        preview = tuple((clean(name)[:45], filled) for name, filled in people[:8])
        footer = (f"Ещё {len(people) - len(preview)} · полный список в параметрах игры."
                  if len(people) > len(preview) else "")
        title = f"Участники · {len(people)} · Пожелания {sum(filled for _, filled in people)}/{len(people)}"
        return {"help": (title, footer), "checklist": preview}

    def group_invite(self, game, host: str, *, closed: bool = False):
        title = game["title"]
        token = game["invite_token"]
        return card("🎁 " + (title if title.casefold() == "тайный санта" else "Тайный Санта · " + title),
                    lead="Набор закрыт" if closed else
                    "После жеребьёвки каждый в личке узнает, кому дарить подарок.",
                    lines=("Организатор: " + host, f"Участников: {game['member_count']}"),
                    artwork="invite"), [[{"text": "Открыть приглашение", "style": "primary",
                                         "url": f"https://t.me/{self.username}?start=g_{token}"}]]

    def refresh_group_invite(self, game_id: int) -> None:
        editor = getattr(self.transport, "update_group_card", None)
        if not editor:
            return
        post = self.store.group_post(game_id)
        now = int(self.clock())
        if not post or post["retry_at"] > now:
            return
        if post["shown_count"] == post["member_count"] and post["shown_state"] == post["state"]:
            self.store.finish_group_edit(post)
            return
        content, keys = self.group_invite(post, post["host"], closed=post["state"] != "open")
        try:
            editor(post["group_id"], post["message_id"], post["kind"],
                   content.plain, content.html, keys, content.photo)
        except ApiError as exc:
            # An edit is supplemental: never post a duplicate or undo a registration.
            LOG.info("Group card edit not confirmed: %s", exc.reason)
            if exc.reason == "not_editable":
                self.store.finish_group_edit(post, gone=True)
            else:
                self.store.finish_group_edit(post, retry_at=now + max(30, exc.retry_after or 0))
        else:
            self.store.finish_group_edit(post)

    def gift_card(self, uid: int, game_id: int, *, illustrated: bool = True) -> tuple[Card, list[list[dict]]]:
        g = self.store.get_game(game_id, uid)
        gift = self.store.my_gift(game_id, uid)
        rules = self.store.get_rules(game_id, uid)
        details = []
        if rules.budget:
            details.append("Бюджет: " + rules.budget)
        if rules.exchange_date:
            details.append("Вручение: " + self.rule_date(rules.exchange_date))
        sections = []
        if gift.wish:
            sections.append(("Что хочет получить", gift.wish))
        if gift.avoid:
            sections.append(("Что не хочет получить", gift.avoid))
        title = f"✉️ Кому ты даришь: {gift.display_name}"
        back = [[button("К игре", f"g:{game_id}")]]
        short_caption = "\n\n".join((title, g.title, "\n".join(details))).rstrip()
        content = card(title, lead=g.title, lines=tuple(details),
                       sections=tuple(sections), note="" if sections else "Получатель не оставил пожеланий. Выбор подарка за тобой.",
                       artwork="letter" if illustrated else "", divide=True, short_caption=short_caption,
                       short_keyboard=[[button("Все пожелания", f"gift_full:{game_id}", style="primary")]] + back)
        return content, back

    def gift_message(self, uid: int, game_id: int) -> tuple[str, list[list[dict]]]:
        content, keys = self.gift_card(uid, game_id)
        return content.plain, keys

    def result(self, uid: int, game_id: int, *, illustrated: bool = True) -> None:
        content, keyboard = self.gift_card(uid, game_id, illustrated=illustrated)
        self.show(uid, content, keyboard, private=True)

    def valid_group(self, chat) -> bool:
        cid = chat.get("id") if isinstance(chat, dict) else None
        return (isinstance(chat, dict) and chat.get("type") in ("group", "supergroup")
                and type(cid) is int and -(1 << 52) < cid < 0)

    def _create_group_draft(self, uid: int, name: str, chat: dict, request_id=None):
        title = chat.get("title")
        title = clean(title)[:64] if isinstance(title, str) else ""
        return self.store.create_group_game(chat["id"], uid, name, title or "Тайный Санта",
                                            request_id=request_id if valid_id(request_id) else None,
                                            draft=True, setup_now=int(self.clock()))

    def _group_setup_prompt(self, game):
        # This link is not an invitation: the private handler verifies ownership.
        live = game.publication == "live"
        return (card("Игра уже опубликована" if live else "Настройка Тайного Санты",
                     lead="Организатор может открыть игру в личке." if live else
                          "Настройки доступны организатору в личке. При первом запуске открой их за 10 минут с первого нажатия."),
                [[{"text": "Открыть игру в личке" if live else "Открыть настройки",
                   "style": "primary", "url": f"https://t.me/{self.username}?start=setup_{game.id}"}]])

    def _group_setup_callback(self, uid: int, name: str, chat: dict, callback: dict) -> None:
        cid = callback.get("id")
        if not isinstance(cid, str) or not cid:
            return
        if not self._allow(uid):
            self.transport.answer(cid, "Слишком часто. Попробуй через несколько секунд.")
            return
        try:
            # A welcome button is shared by every member and may outlive games;
            # its message ID must not be used as the request's idempotency key.
            game = self._create_group_draft(uid, name, chat)
        except StoreError as exc:
            token = self.store.open_group_invite(chat["id"]) if exc.code == "group_busy" else None
            if not token:
                self.transport.answer(cid, ERRORS.get(exc.code, "Не получилось создать игру."))
                return
            content = card("Набор открыт", lead="Открой приглашение, чтобы вступить в игру.")
            keys = [[{"text": "Посмотреть приглашение", "style": "primary",
                      "url": f"https://t.me/{self.username}?start=g_{token}"}]]
        else:
            content, keys = self._group_setup_prompt(game)
        try:
            self.transport.send_ephemeral_group_setup(chat["id"], cid, content.plain, keys)
        except ApiError:
            # Never turn a sender-only response into a public message. The
            # organizer can resume the durable draft via /santa or their DM.
            self.transport.answer(cid, "Если кнопка не появилась, открой бота в личке или отправь /santa.")
        else:
            self.transport.answer(cid)

    def group_setup(self, uid: int, name: str, chat: dict, message: dict) -> None:
        if not isinstance(message.get("text"), str) or message.get("sender_chat"):
            return
        command = message["text"].strip().split(maxsplit=1)
        if not command:
            return
        cmd, _, target = command[0].partition("@")
        if target and target.casefold() != self.username.casefold():
            return
        if cmd not in {"/santa", "/santa_reset"} or not self._allow(uid):
            return
        group_id = chat["id"]
        if cmd == "/santa_reset":
            if uid in self.transport.group_admins(group_id):
                removed = self.store.discard_group_draft(group_id)
                self.transport.send_group(group_id, "Черновик снят. Можно начать заново через /santa." if removed else
                                          "Нет черновика для сброса. Опубликованные игры не затронуты.")
            return
        try:
            g = self._create_group_draft(uid, name, chat, message.get("message_id"))
        except StoreError as exc:
            if exc.code == "group_busy" and self.store.open_group_invite(group_id):
                self.transport.send_group(group_id, "Набор уже открыт. Нажми «Открыть приглашение» в посте об игре.")
            else:
                self.transport.send_group(group_id, ERRORS.get(exc.code, "Не получилось создать игру."))
            return
        # The command has no callback context for a sender-only message.
        content, keys = self._group_setup_prompt(g)
        self.show(group_id, content, keys)

    def group_draft(self, uid: int, game, *, edit: bool = False) -> None:
        self.store.activate_group_draft(game.id, uid, int(self.clock()))
        rules = self.store.get_rules(game.id, uid)
        lines = ("Бюджет: " + (rules.budget or "не задан"),
                 "Вручение: " + (self.rule_date(rules.exchange_date) if rules.exchange_date else "не задано"))
        if game.publication == "publishing":
            self.show(uid, card("Проверь пост в группе", lead=game.title,
                               note="Telegram не подтвердил отправку. Если пост виден, подтверди это. "
                                    "Только если поста нет, вернись к черновику."),
                      [[button("Пост виден", f"post_found:{game.id}", style="primary")],
                       [button("Поста нет", f"post_missing:{game.id}")]], edit=edit)
            return
        self.show(uid, card("Настройка игры", lead=game.title, lines=lines,
                           note="Это черновик. Приглашение появится в группе после публикации.", artwork="plan",
                           **self.roster(uid, game.id)),
                  [[button("Опубликовать приглашение", f"publish:{game.id}", style="primary")],
                   [button("Бюджет", f"budget:{game.id}"), button("Дата вручения", f"handoff:{game.id}")],
                   [button("Отменить черновик", f"delete_ask:{game.id}"), button("Мои игры", "games:0")]],
                  edit=edit)

    def publish_group(self, uid: int, game) -> None:
        group_id = game.group_id
        if game.publication != "draft" or group_id is None:
            self.game(uid, game.id)
            return
        self.store.activate_group_draft(game.id, uid, int(self.clock()))
        host = next(member.display_name for member in self.store.list_members(game.id, uid)
                    if member.user_id == uid)
        if not self.store.change_publication(game.id, uid, previous="draft", next_state="publishing"):
            self.game(uid, game.id)
            return
        try:
            content, keys = self.group_invite({"title": game.title, "invite_token": game.invite_token,
                                               "member_count": game.member_count}, host)
            sent = self.show(group_id, content, keys)
            if not isinstance(sent, dict) or not valid_id(sent.get("message_id")):
                self.game(uid, game.id)
                return
            kind = "rich" if sent.get("rich_message") else "photo" if sent.get("photo") else "text"
            self.store.remember_group_post(game.id, uid, sent["message_id"], kind, shown_count=game.member_count)
        except ApiError as exc:
            if exc.status in (400, 403, 404, 429):
                self.store.change_publication(game.id, uid, previous="publishing", next_state="draft")
                self.show(uid, card("Пост не опубликован",
                                   lead="Telegram ограничил отправку. Подожди немного и попробуй снова."
                                        if exc.status == 429 else "Проверь, что бот может отправлять сообщения в группу."),
                          [[button("К черновику", f"g:{game.id}")]])
            else:
                self.game(uid, game.id)
            return
        self.store.change_publication(game.id, uid, previous="publishing", next_state="live")
        self.game(uid, game.id, published=True)


    def handle(self, update: dict) -> None:
        if not isinstance(update, dict):
            return
        membership = update.get("my_chat_member")
        if isinstance(membership, dict) and self.valid_group(membership.get("chat")):
            old, new = membership.get("old_chat_member"), membership.get("new_chat_member")
            if (isinstance(old, dict) and isinstance(new, dict) and
                    old.get("status") in ("left", "kicked") and
                    (new.get("status") in ("member", "administrator") or
                     (new.get("status") == "restricted" and new.get("is_member") is True))):
                self.show(membership["chat"]["id"], card("🎁 Тайный Санта",
                          lead="Игру настраивает один человек. Остальные смогут вступить по приглашению.",
                          note="Если кнопки не видно: /santa.",
                          artwork="invite"), [[button("Стать организатором", "group_setup", style="primary")]])
            return
        cb = update.get("callback_query")
        message = cb.get("message") if isinstance(cb, dict) else update.get("message")
        if not isinstance(message, dict):
            if isinstance(cb, dict) and isinstance(cb.get("id"), str):
                self.transport.answer(cb["id"])
            return
        actor = cb.get("from") if isinstance(cb, dict) else message.get("from")
        chat = message.get("chat")
        if not isinstance(actor, dict) or not valid_id(actor.get("id")) or actor.get("is_bot"):
            return
        uid = actor["id"]
        name = clean(" ".join(x for x in (actor.get("first_name"), actor.get("last_name"))
                              if isinstance(x, str)))[:128] or "Участник"
        if self.valid_group(chat):
            if cb is None:
                self.group_setup(uid, name, chat, message)
                return
            if isinstance(cb, dict) and cb.get("data") == "group_setup":
                self._group_setup_callback(uid, name, chat, cb)
                return
        if (not isinstance(chat, dict) or
                chat.get("type") != "private" or not valid_id(chat.get("id")) or chat["id"] != uid):
            if isinstance(cb, dict) and isinstance(cb.get("id"), str):
                self.transport.answer(cb["id"], "Открой личный чат с ботом.")
            return
        allowed = self._allow(uid)
        if isinstance(cb, dict) and isinstance(cb.get("id"), str):
            # Acknowledging the button is independent of doing the action.
            self.transport.answer(cb["id"], None if allowed else "Слишком часто. Попробуй через несколько секунд.")
        if not allowed:
            if cb is None and isinstance(message.get("text"), str):
                now = self.clock()
                if self._text_cooldown.get(uid, float("-inf")) + 10 <= now:
                    self._text_cooldown[uid] = now
                    self._text_cooldown.move_to_end(uid)
                    if len(self._text_cooldown) > 4096:
                        self._text_cooldown.popitem(last=False)
                    self.transport.send(uid, "Слишком много сообщений подряд. Подожди несколько секунд и повтори последнее.")
            return
        try:
            self._seen_private(uid)
            if isinstance(cb, dict):
                if isinstance(cb.get("data"), str):
                    data = cb["data"]
                    state = self.pending.get(uid)
                    if state:
                        expected = f'{state[0].removeprefix("confirm_")}:{state[1]}'
                        same_confirmation = state[0] in {"confirm_draw", "confirm_delete", "confirm_leave"} and (
                            data == expected or data.startswith(expected + ":"))
                        if not same_confirmation:
                            self.pending.pop(uid, None)
                    menu = {"home", "games", "mygifts", "g", "rules", "members", "exclude"}
                    mid = message.get("message_id")
                    rich = message.get("rich_message")
                    blocks = rich.get("blocks", []) if isinstance(rich, dict) else []
                    has_photo = bool(message.get("photo")) or (isinstance(blocks, list) and
                        any(isinstance(b, dict) and b.get("type") == "photo" for b in blocks))
                    if (data.partition(":")[0] in menu and valid_id(mid)
                            and not message.get("has_protected_content") and not has_photo):
                        self._menu_anchor = (uid, mid)
                    try:
                        self.action(uid, name, data)
                    finally:
                        self._menu_anchor = None
            elif isinstance(message.get("text"), str):
                self.message(uid, name, message["text"], message.get("message_id"))
            else:
                self.transport.send(uid, "Я принимаю текст. Выбери команду в меню или отправь текстом.",
                                    [[button("В меню", "home")]])
        except StoreError as exc:
            self.transport.send(uid, ERRORS.get(exc.code, "Не получилось выполнить действие."),
                                [[button("Мои игры", "games:0")]])

    def message(self, uid: int, name: str, raw: str, request_id) -> None:
        text = clean(raw, multiline=True)
        words = text.split(maxsplit=1)
        if not words:
            return
        cmd, arg = words[0], words[1] if len(words) == 2 else ""
        if cmd.startswith("/"):
            command, _, target = cmd.partition("@")
            if target and target.casefold() != self.username.casefold():
                return
            prior = self.pending.pop(uid, None)
            if command == "/start" and arg:
                if re.fullmatch(r"setup_[0-9]{1,16}", arg):
                    game = self.store.get_game(int(arg[6:]), uid)
                    if game.owner_id != uid or game.group_id is None:
                        raise StoreError("owner_only")
                    self.game(uid, game.id)
                    return
                if not arg.startswith("g_") or not TOKEN.fullmatch(arg[2:]):
                    self.transport.send(uid, "Ссылка на игру недействительна.", [[button("В меню", "home")]])
                    return
                g = self.store.peek_invite(arg[2:])
                try:
                    self.store.get_game(g.id, uid)
                except StoreError as exc:
                    if exc.code != "not_found":
                        raise
                else:
                    self.game(uid, g.id)
                    return
                if g.state == "drawn":
                    self.transport.send(uid, "Набор в эту игру уже закрыт.", [[button("В меню", "home")]])
                    return
                rules = self.store.get_invite_rules(arg[2:])
                lines = []
                if rules.budget:
                    lines.append("Бюджет: " + rules.budget)
                if rules.exchange_date:
                    lines.append("Вручение: " + self.rule_date(rules.exchange_date))
                self.show(uid, card(g.title, lead="Присоединяйся к обмену подарками.", lines=tuple(lines),
                                   note="После жеребьёвки сюда придёт имя получателя."),
                          [[button("Участвовать", f"j:{arg[2:]}", style="primary")],
                           [button("Не сейчас", "home")]])
            elif command in ("/start", "/help"):
                if command == "/start":
                    # An intentional private Start remains valid even when the
                    # user opens a group game after a process restart.
                    self._seen_private(uid, eligible=True)
                self.home(uid)
            elif command == "/new":
                self.action(uid, name, "new")
            elif command == "/games":
                self.games(uid)
            elif command == "/mygift":
                self.games(uid, draw_only=True)
            elif command == "/privacy":
                self.privacy(uid)
            elif command == "/preview":
                self.preview(uid)
            elif command == "/cancel":
                if prior and prior[0] in ("wish", "avoid") and isinstance(prior[1], int):
                    self.wishes(uid, prior[1], artwork=False, status="Без изменений.")
                elif prior and isinstance(prior[1], int) and prior[0] in ("budget", "handoff"):
                    self.rules(uid, prior[1])
                elif prior and isinstance(prior[1], int) and prior[0] == "schedule":
                    self.game(uid, prior[1], illustrated=False)
                else:
                    self.transport.send(uid, "Отменено.", [[button("В меню", "home")]])
            else:
                self.transport.send(uid, "Не знаю такую команду. Открой /help.")
            return

        state = self.pending.get(uid)
        if not state or state[2] <= self.clock():
            self.pending.pop(uid, None)
            self.transport.send(uid, "Выбери действие в меню.", [[button("В меню", "home")]])
            return
        mode, gid, _, _, _ = state
        if mode == "new":
            title = clean(text)
            if not 1 <= len(title) <= 64:
                self.transport.send(uid, "Название должно быть от 1 до 64 символов.")
                return
            game = self.store.create_game(uid, name, title, request_id=request_id if valid_id(request_id) else None)
            self.pending.pop(uid, None)
            self.game(uid, game.id)
        elif mode == "alias":
            alias = clean(text)
            if not 1 <= len(alias) <= 64:
                self.transport.send(uid, "Введи другое имя от 1 до 64 символов.")
                return
            game = self.store.join_game(gid, uid, alias)
            if game.group_id is not None:
                self.store.queue_owner_card_refresh(game.id)
            self.pending.pop(uid, None)
            self.game(uid, game.id)
        elif mode in ("wish", "avoid"):
            if len(text) > 500:
                self.transport.send(uid, "Поле должно быть не длиннее 500 символов.")
                return
            save = self.store.set_wish if mode == "wish" else self.store.set_avoid
            changed = save(gid, uid, text)
            self.pending.pop(uid, None)
            self.wishes(uid, gid, artwork=False, status="Сохранено." if changed else "Без изменений.")
        elif mode in ("budget", "handoff"):
            value = "" if text == "-" else clean(text)
            if mode == "budget" and len(value) > 80:
                self.transport.send(uid, "Бюджет должен быть не длиннее 80 символов.")
                return
            if mode == "handoff" and value:
                try:
                    value = datetime.strptime(value, "%d.%m.%Y").date().isoformat()
                except ValueError:
                    self.transport.send(uid, "Введи дату в формате ДД.ММ.ГГГГ, например 31.12.2026.")
                    return
            fields = {"budget" if mode == "budget" else "exchange_date": value}
            self.store.set_rules(gid, uid, **fields)
            self.pending.pop(uid, None)
            self.rules(uid, gid)
        elif mode == "schedule":
            try:
                epoch = local_date(text, int(self.clock()))
            except ValueError:
                self.transport.send(uid, "Напиши дату и время: 31.12.2026 18:00. По умолчанию это МСК. "
                                    "Для другого пояса добавь смещение, например +05:00. "
                                    "Время должно быть от минуты до года вперёд.")
                return
            self.store.set_draw_at(gid, uid, epoch)
            self.pending.pop(uid, None)
            self.game(uid, gid, illustrated=False)

    def action(self, uid: int, name: str, data: str) -> None:
        if len(data.encode("utf-8", errors="replace")) > 64:
            return
        parts = data.split(":")
        action = parts[0]
        if len(parts) == 1:
            if action == "home":
                self.pending.pop(uid, None)
                self.home(uid)
            elif action == "privacy":
                self.privacy(uid)
            elif action == "preview":
                self.preview(uid)
            elif action == "new":
                self._expect(uid, "new")
                self.show(uid, card("Название игры", lead="Напиши название одним сообщением.",
                                    sample="Новый год дома",
                                    note="Ты тоже участвуешь в обмене. /cancel — отменить."))
            return
        if action == "preview" and len(parts) == 2:
            self.preview(uid, parts[1])
            return
        if action == "j" and len(parts) == 2 and TOKEN.fullmatch(parts[1]):
            try:
                g = self.store.join_game(parts[1], uid, name)
            except StoreError as exc:
                if exc.code != "name_taken":
                    raise
                self._expect(uid, "alias", parts[1])
                self.transport.send(uid, "В игре уже есть участник с таким именем. "
                                    "Напиши, как тебя будут узнавать друзья. /cancel — отменить.")
                return
            self.pending.pop(uid, None)
            self.game(uid, g.id)
            if g.group_id is not None:
                self.store.queue_owner_card_refresh(g.id)
            return
        if len(parts) not in (2, 3, 4, 5) or not all(re.fullmatch(r"[0-9]{1,16}", p) for p in parts[1:]):
            return
        gid = int(parts[1])
        if action in ("games", "mygifts") and len(parts) == 2:
            self.pending.pop(uid, None)
            self.games(uid, gid, draw_only=(action == "mygifts"))
            return
        if gid < 1:
            return
        expected = {"members": (3,), "exB": (3,), "exSet": (4,), "exDel": (4, 5),
                    "exclude": (2, 3), "draw": (2, 3), "delete": (2, 3), "leave": (2, 3)}.get(action, (2,))
        if len(parts) not in expected:
            return
        g = self.store.get_game(gid, uid)
        back = [[button("К игре", f"g:{gid}")]]
        owner_only = {"invite", "members", "confirm", "draw", "schedule", "unschedule", "delete_ask", "delete",
                      "rules", "budget", "handoff", "exclude", "exA", "exB", "exSet", "exDel",
                      "publish", "post_found", "post_missing"}
        if action in owner_only and g.owner_id != uid:
            self.transport.send(uid, ERRORS["owner_only"], back)
            return
        if g.publication != "live" and action not in {"g", "budget", "handoff", "delete_ask", "delete",
                                                        "publish", "post_found", "post_missing", "rules"}:
            self.game(uid, gid)
            return
        if action == "g":
            self.pending.pop(uid, None)
            self.game(uid, gid)
        elif action == "publish":
            self.publish_group(uid, g)
        elif action in {"post_found", "post_missing"}:
            if g.publication == "publishing":
                next_state = "live" if action == "post_found" or g.member_count > 1 else "draft"
                self.store.change_publication(gid, uid, previous="publishing", next_state=next_state)
            self.game(uid, gid)
        elif action == "invite":
            if g.state != "open" or not g.invite_token:
                self.transport.send(uid, ERRORS["game_closed"], back)
                return
            url = f"https://t.me/{self.username}?start=g_{g.invite_token}"
            self.show(uid, card("Ссылка на игру", lead=g.title, lines=(url,),
                                note="Перешли только тем, кого хочешь пригласить."),
                      [[{"text": "Скопировать ссылку", "copy_text": {"text": url}, "style": "primary"}]] + back)
        elif action == "members":
            people = self.store.list_wish_statuses(gid, uid)
            start = min(int(parts[2]), max(0, (len(people) - 1) // PAGE * PAGE))
            shown = people[start:start + PAGE]
            nav = []
            if start:
                nav.append(button("Назад", f"members:{gid}:{max(0, start - PAGE)}"))
            if start + PAGE < len(people):
                nav.append(button("Дальше", f"members:{gid}:{start + PAGE}"))
            self.show(uid, card("Участники",
                                lead=f"Пожелания заполнили: {sum(filled for _, filled in people)} из {len(people)}",
                                checklist=tuple((clean(name), filled) for name, filled in shown)),
                      ([nav] if nav else []) + back, edit=True)
        elif action == "confirm":
            if g.state == "drawn":
                self.game(uid, gid)
            else:
                self.confirm_draw(uid, gid)
        elif action == "draw":
            state = self.pending.get(uid)
            nonce = parts[2] if len(parts) == 3 else ""
            if g.state != "drawn" and (not state or not nonce or state[4] != nonce):
                self.transport.send(uid, "Эта кнопка устарела. Используй последнее подтверждение или открой его заново.",
                                    [[button("К подтверждению", f"confirm:{gid}")]] + back)
                return
            if g.state != "drawn" and not self._confirmed(uid, "confirm_draw", gid, back):
                return
            try:
                changed = self.store.draw_game(gid, uid,
                                               confirmed_members=state[3] if g.state != "drawn" and state else None)
            except StoreError as exc:
                if exc.code == "roster_changed":
                    self.confirm_draw(uid, gid, changed=True)
                    return
                if exc.code == "impossible_draw":
                    self.pending.pop(uid, None)
                    self.transport.send(uid, ERRORS[exc.code],
                                        [[button("Изменить исключения", f"exclude:{gid}", style="primary")]] + back)
                    return
                if exc.code == "too_few":
                    self.game(uid, gid, illustrated=False)
                    return
                raise
            self.pending.pop(uid, None)
            self.show(uid, card("Имена распределены" if changed else "Имена уже распределены",
                               lead="Результаты отправляются в личку." if changed else "Результаты не изменились.",
                               note="Если конверт ещё не пришёл, результат уже можно открыть через /mygift." if changed else ""),
                      [[button("Кому я дарю", f"gift:{gid}", style="primary")]] + back)
        elif action in ("gift", "gift_full"):
            self.result(uid, gid, illustrated=(action == "gift"))
        elif action in ("wish", "wishback"):
            self.wishes(uid, gid, artwork=(action == "wish"))
        elif action in ("wish_edit", "avoid_edit"):
            avoid = action == "avoid_edit"
            self._expect(uid, "avoid" if avoid else "wish", gid)
            value = (self.store.get_avoid if avoid else self.store.get_wish)(gid, uid)
            choices = [[button("Назад к пожеланиям", f"wishback:{gid}")]]
            if value:
                choices.append([button("Очистить поле", f'{"avoid" if avoid else "wish"}_clear:{gid}')])
            self.show(uid, card("Лучше не дарить" if avoid else "Хочу получить",
                               lead="Напиши пожелание одним сообщением.",
                               sample="Ароматические свечи" if avoid else "Кофе в зёрнах",
                               note="До 500 символов. Без телефона и адреса."), choices)
        elif action == "wish_privacy":
            keys = []
            old, avoid = self.store.get_preferences(gid, uid)
            if old:
                keys.append([button("Удалить «хочу»", f"wish_clear:{gid}")])
            if avoid:
                keys.append([button("Удалить «не хочу»", f"avoid_clear:{gid}")])
            self.transport.send(uid, "Какое поле удалить?", keys + [[button("Назад к пожеланиям", f"wishback:{gid}")]])
        elif action in ("wish_clear", "avoid_clear"):
            clear = self.store.clear_wish if action == "wish_clear" else self.store.clear_avoid
            changed = clear(gid, uid)
            self.wishes(uid, gid, artwork=False, status="Поле очищено." if changed else "Без изменений.")
        elif action == "rules":
            self.rules(uid, gid)
        elif action in ("budget", "handoff"):
            if g.state != "open":
                self.transport.send(uid, ERRORS["game_closed"], back)
                return
            self._expect(uid, action, gid)
            is_budget = action == "budget"
            self.show(uid, card("Бюджет подарка" if is_budget else "Дата вручения",
                               lead="Укажи сумму или диапазон." if is_budget else "Введи день обмена подарками, не дату жеребьёвки.",
                               sample="1500–2000 ₽" if is_budget else "31.12.2026",
                               note="Чтобы очистить поле, отправь один дефис: -."),
                      [[button("К параметрам", f"rules:{gid}")]])
        elif action == "exclude":
            self.exclusions(uid, gid, int(parts[2]) if len(parts) == 3 else 0)
        elif action in ("exA", "exB"):
            if g.state != "open" or g.member_count > 16:
                self.transport.send(uid, ERRORS["game_closed" if g.state != "open" else "exclusions_limit"], back)
                return
            people = self.store.list_members(gid, uid)
            first = int(parts[2]) if action == "exB" else None
            if first and first not in {m.user_id for m in people}:
                self.exclusions(uid, gid)
                return
            keyboard = [[button(m.display_name, f"exB:{gid}:{m.user_id}" if first is None
                                  else f"exSet:{gid}:{first}:{m.user_id}")]
                        for m in people if m.user_id != first]
            self.transport.send(uid, "Кого исключить из пары?" if first is None else
                                "Выбери второго: они не смогут вытянуть друг друга.",
                                keyboard + [[button("К исключениям", f"exclude:{gid}")]])
        elif action in ("exSet", "exDel"):
            self.store.set_exclusion(gid, uid, int(parts[2]), int(parts[3]), enabled=(action == "exSet"))
            self.exclusions(uid, gid, int(parts[4]) if len(parts) == 5 else 0)
        elif action == "schedule":
            if g.state != "open":
                self.transport.send(uid, ERRORS["game_closed"], back)
                return
            self._expect(uid, "schedule", gid)
            self.show(uid, card("Время жеребьёвки",
                               lead="Введи дату и время по Москве. Нужно минимум три участника.",
                               sample="31.12.2026 18:00",
                               help=("Другой часовой пояс", "Допиши смещение в конце, например +05:00.")), back)
        elif action == "unschedule":
            self.store.set_draw_at(gid, uid, None)
            self.game(uid, gid, illustrated=False)
        elif action in ("delete_ask", "leave_ask"):
            delete = action == "delete_ask"
            nonce = str(secrets.randbelow(900_000_000) + 100_000_000)
            self._expect(uid, "confirm_delete" if delete else "confirm_leave", gid, nonce=nonce)
            self.transport.send(uid, "Удалить игру для всех? Восстановить её нельзя." if delete else
                                "Выйти из этой игры? Твоё пожелание будет удалено из игры.",
                                [[button("Да, удалить" if delete else "Да, выйти",
                                         f'{"delete" if delete else "leave"}:{gid}:{nonce}', style="danger")]] + back)
        elif action in ("delete", "leave"):
            if not self._confirmed(uid, "confirm_" + action, gid, back, nonce=parts[2] if len(parts) == 3 else ""):
                return
            if action == "delete":
                self.store.delete_game(gid, uid)
            else:
                self.store.leave_game(gid, uid)
                if g.group_id is not None:
                    self.store.queue_owner_card_refresh(gid)
            self.pending.pop(uid, None)
            self.transport.send(uid, "Игра удалена." if action == "delete" else "Ты вышел из игры.",
                                [[button("Мои игры", "games:0")]])

    def wishes(self, uid: int, gid: int, *, artwork: bool, status: str = "") -> None:
        g = self.store.get_game(gid, uid)
        old, avoid = self.store.get_preferences(gid, uid)
        keys = [[button("Хочу получить", f"wish_edit:{gid}"), button("Лучше не дарить", f"avoid_edit:{gid}")]]
        if g.state == "drawn" and (old or avoid):
            keys.append([button("Удалить пожелание", f"wish_privacy:{gid}")])
        keys.append([button("К игре", f"g:{gid}")])
        sections = tuple((label, value) for label, value in (("Хочу получить", old), ("Лучше не дарить", avoid)) if value)
        note = ("Твой Санта получит уведомление об изменениях в личку. Организатор видит только статус заполнения."
                if g.state == "drawn" else
                "Текст увидит только тот, кто дарит тебе. Организатор увидит только статус заполнения.")
        self.show(uid, card("📝 Твои пожелания", lead=status or ("Оба поля необязательны." if not sections else ""),
                           artwork="wish" if artwork else "", sections=sections, note=note),
                  keys, private=True)

    def confirm_draw(self, uid: int, gid: int, *, changed: bool = False) -> None:
        people = self.store.list_members(gid, uid)
        if len(people) < 3:
            self.game(uid, gid, illustrated=False)
            return
        nonce = str(secrets.randbelow(900_000_000) + 100_000_000)
        self._expect(uid, "confirm_draw", gid,
                     confirmed_members=tuple(sorted(member.user_id for member in people)), nonce=nonce)
        lead = f"Участников: {len(people)}"
        if changed:
            lead = "Состав изменился. Проверь и подтверди заново.\n" + lead
        self.show(uid, card("Провести жеребьёвку?", lead=lead,
                            note="Бот разошлёт имена в личку. После этого состав и пары изменить нельзя."),
                  [[button("Распределить имена", f"draw:{gid}:{nonce}", style="success")],
                   [button("Участники", f"members:{gid}:0"), button("К игре", f"g:{gid}")]])

    def _confirmed(self, uid: int, mode: str, game_id: int, back: list[list[dict]], *, nonce: str | None = None) -> bool:
        state = self.pending.get(uid)
        if (state and state[:2] == (mode, game_id) and state[2] > self.clock()
                and (nonce is None or bool(nonce) and nonce == state[4])):
            return True
        self.transport.send(uid, "Подтверждение устарело. Открой действие заново.", back)
        return False

    @staticmethod
    def rule_date(value: str) -> str:
        return datetime.strptime(value, "%Y-%m-%d").strftime("%d.%m.%Y")

    def rules(self, uid: int, gid: int) -> None:
        rules = self.store.get_rules(gid, uid)
        date_text = self.rule_date(rules.exchange_date) if rules.exchange_date else "не указана"
        g = self.store.get_game(gid, uid)
        keyboard = []
        if g.publication != "live":
            self.game(uid, gid)
            return
        if g.state == "open":
            keyboard.extend([[button("Бюджет", f"budget:{gid}"), button("Дата вручения", f"handoff:{gid}")],
                             [button("Исключения", f"exclude:{gid}")]])
        if g.member_count > 8 or g.state == "drawn":
            keyboard.append([button("Полный список", f"members:{gid}:0")])
        keyboard.append([button("К игре", f"g:{gid}"), button("Удалить игру", f"delete_ask:{gid}")])
        self.show(uid, card("Параметры игры",
                           lines=(f"Бюджет: {rules.budget or 'не указан'}", f"Вручение: {date_text}"),
                           note="Дата вручения и дата жеребьёвки настраиваются отдельно." if g.state == "open" else ""),
                  keyboard, edit=True)

    def exclusions(self, uid: int, gid: int, start: int = 0) -> None:
        g = self.store.get_game(gid, uid)
        if g.state != "open":
            self.send_closed_exclusions(uid, gid)
            return
        rules = self.store.list_exclusions(gid, uid)
        names = {m.user_id: m.display_name for m in self.store.list_members(gid, uid)}
        start = min((start // EXCLUSION_PAGE) * EXCLUSION_PAGE,
                    ((max(0, len(rules) - 1)) // EXCLUSION_PAGE) * EXCLUSION_PAGE)
        visible = rules[start:start + EXCLUSION_PAGE]
        # Numbers link the short buttons to the unabridged names even when
        # Telegram truncates long labels on a narrow phone.
        pairs = []
        keys = []
        for number, (a, b) in enumerate(visible, start + 1):
            left, right = names.get(a, "Участник"), names.get(b, "Участник")
            pairs.append(f"{number}. {left} ↔ {right}")
            keys.append([button(f"Убрать: №{number} · {left[:16]} и {right[:16]}",
                                f"exDel:{gid}:{a}:{b}:{start}")])
        nav = []
        if start:
            nav.append(button("Назад", f"exclude:{gid}:{start-EXCLUSION_PAGE}"))
        if start + EXCLUSION_PAGE < len(rules):
            nav.append(button("Дальше", f"exclude:{gid}:{start+EXCLUSION_PAGE}"))
        if nav:
            keys.append(nav)
        keys.append([button("Добавить исключение", f"exA:{gid}"), button("К параметрам", f"rules:{gid}")])
        self.transport.send(uid, "Исключения\n\nЭти двое не смогут вытянуть друг друга." +
                            (f" Пары {start+1}–{start+len(visible)} из {len(rules)}."
                             if len(rules) > EXCLUSION_PAGE else "") +
                            ("\n\n" + "\n".join(pairs) if pairs else ""), keys)

    def send_closed_exclusions(self, uid: int, gid: int) -> None:
        self.transport.send(uid, "Имена уже распределены. Исключения больше не меняются.",
                            [[button("К игре", f"g:{gid}")]])
