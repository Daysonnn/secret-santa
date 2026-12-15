"""Offline Bot API wire contracts for ordinary, universally rendered Telegram photos."""
import io
import json
import os
import tempfile
import unittest
from contextlib import closing
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import Mock, patch

from santa_bot.app import BotApp
from santa_bot.cards import card
from santa_bot.store import Store
from santa_bot.telegram import ApiError, ConfigurationError, TelegramClient
from tools.demo import Conversation

DUMMY = "7001:" + "a" * 24


class Reply(io.BytesIO):
    def __init__(self, status=200, why=""):
        self.status = status
        doc = {"ok": True, "result": {"message_id": 11}} if status == 200 else {
            "ok": False, "error_code": status, "description": why}
        super().__init__(json.dumps(doc).encode())

    def getcode(self):
        return self.status


class PhotoCompatTests(unittest.TestCase):
    def setUp(self):
        from santa_bot import telegram
        self.bytes = (telegram.ASSET_DIR / "invite.jpg").read_bytes()
        self.art = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.photo = self.art / "invite.jpg"
        self.photo.write_bytes(self.bytes)
        self.enterContext(patch("santa_bot.telegram.ASSET_DIR", self.art))
        self.keys = [[{"text": "К игре", "callback_data": "g:1"}]]
        self.short_keys = [[{"text": "Все пожелания", "callback_data": "gift_full:1"}], *self.keys]
        self.opener = Mock()
        self.plain = "Мой <бирка>\nЛена & Аня, нужен <b>текст</b>"
        self.rich = "<h3>Моя бирка</h3>"
        self.client = self.make()

    def make(self, mode="native"):
        with patch.dict(os.environ, {"SANTA_PHOTO_MODE": mode}):
            return TelegramClient(DUMMY, opener=self.opener)

    def send(self, plain=None, **kw):
        return self.client.send_rich(617, plain if plain is not None else self.plain, self.rich, self.keys,
                                     photo=self.photo, once=True, protect=True, **kw)

    def reqs(self):
        return [c.args[0] for c in self.opener.open.call_args_list]

    @staticmethod
    def parts(req):
        wire = f"Content-Type: {req.get_header('Content-type')}\r\n\r\n".encode() + req.data
        m = BytesParser(policy=policy.default).parsebytes(wire)
        return {p.get_param("name", header="content-disposition"): p for p in m.iter_parts()}

    def methods(self):
        return [req.full_url.rsplit("/", 1)[-1] for req in self.reqs()]

    def test_draw_letters_and_wishes_stay_in_dm_and_copyable_over_each_wire_format(self):
        actual_art = card("Письмо", artwork="letter").photo.parent
        with patch("santa_bot.telegram.ASSET_DIR", actual_art), closing(Store(":memory:")) as st:
            game = st.create_game(617, "Саша", "Новогодняя игра")
            for uid, name in ((618, "Лера"), (619, "Максим")):
                st.join_game(game.invite_token, uid, name)
                st.set_wish(game.id, uid, "Книга & кофе")
            st.mark_dm_ready(617)
            st.draw_game(game.id, 617)
            app = BotApp(st, self.client, "FixtureSantaBot", clock=lambda: 2_000_000_000)
            ui = Conversation(app)

            def payload(req):
                if req.get_header("Content-type").startswith("multipart"):
                    return {k: v.get_payload(decode=True) for k, v in self.parts(req).items()}
                return json.loads(req.data)

            routes = [
                (app.flush_deliveries, [Reply()], ["sendRichMessage"]),
                (lambda: ui.press(617, "Саша", f"gift:{game.id}"),
                 [Reply(), Reply(404, "Not Found"), Reply()], ["sendRichMessage", "sendPhoto"]),
                (lambda: ui.press(617, "Саша", f"gift:{game.id}"),
                 [Reply(), Reply(404, "Not Found"), Reply(403, "Forbidden: CHAT_SEND_PHOTOS_FORBIDDEN"), Reply()],
                 ["sendRichMessage", "sendPhoto", "sendMessage"]),
                (lambda: ui.press(617, "Саша", f"gift_full:{game.id}"),
                 [Reply(), Reply(404, "Not Found"), Reply()], ["sendRichMessage", "sendMessage"]),
                (lambda: ui.press(617, "Саша", f"wish:{game.id}"),
                 [Reply(), Reply()], ["sendRichMessage"]),
            ]
            for action, responses, methods in routes:
                with self.subTest(methods=methods):
                    self.opener.reset_mock()
                    self.opener.open.side_effect = responses
                    action()
                    requests = [r for r in self.reqs() if not r.full_url.endswith("/answerCallbackQuery")]
                    self.assertEqual([r.full_url.rsplit("/", 1)[-1] for r in requests], methods)
                    for req in requests:
                        body = payload(req)
                        self.assertIn(body["chat_id"], (617, b"617"))
                        self.assertNotIn("protect_content", body)
                        self.assertNotIn("message_id", body)

    def test_explicit_classic_one_upload_exact_public_api_contract(self):
        self.client = self.make("classic")
        self.opener.open.return_value = Reply()
        with self.assertLogs("santa_bot.telegram", level="INFO") as logs:
            self.send(short_caption="короткая", short_keyboard=self.short_keys)
        self.assertEqual(self.methods(), ["sendPhoto"])
        parts = self.parts(self.reqs()[0])
        self.assertEqual(set(parts), {"chat_id", "protect_content", "reply_markup", "parse_mode", "caption", "photo"})
        by = lambda name: parts[name].get_payload(decode=True)
        self.assertEqual(by("photo"), self.bytes)
        self.assertEqual(parts["photo"].get_content_type(), "image/jpeg")
        self.assertEqual(parts["photo"].get_filename(), "board.jpg")
        self.assertEqual(by("chat_id"), b"617")
        self.assertEqual(by("protect_content"), b"true")
        self.assertEqual(json.loads(by("reply_markup")), {"inline_keyboard": self.keys})
        self.assertEqual(by("parse_mode"), b"HTML")
        self.assertEqual(by("caption").decode(), "<b>Мой &lt;бирка&gt;</b>\nЛена &amp; Аня, нужен &lt;b&gt;текст&lt;/b&gt;")
        line = " ".join(logs.output)
        self.assertIn("classic-photo (accepted)", line)
        for sensitive in (DUMMY, "617", "http", "Лена", "gift_full", str(self.photo)):
            self.assertNotIn(sensitive, line)

    def test_native_method_or_entity_rejection_falls_back_to_real_photo(self):
        for status, why in [(404, "Not Found"), (400, "Bad Request: can't parse rich message"),
                            (403, "Forbidden: rich messages are not supported")]:
            with self.subTest(why=why):
                self.opener.reset_mock()
                self.opener.open.side_effect = [Reply(status, why), Reply()]
                self.send()
                self.assertEqual(self.methods(), ["sendRichMessage", "sendPhoto"])
                photo = self.parts(self.reqs()[1])
                self.assertEqual(photo["photo"].get_payload(decode=True), self.bytes)
                self.assertEqual(photo["protect_content"].get_payload(decode=True), b"true")

    def test_actual_permission_refusal_on_photo_falls_back_full_text_once(self):
        self.opener.open.side_effect = [Reply(404, "Not Found"),
                                        Reply(403, "Forbidden: CHAT_SEND_PHOTOS_FORBIDDEN"), Reply()]
        self.send()
        self.assertEqual(self.methods(), ["sendRichMessage", "sendPhoto", "sendMessage"])
        data = json.loads(self.reqs()[-1].data)
        self.assertEqual(data["chat_id"], 617)
        self.assertIs(data["protect_content"], True)
        self.assertEqual(data["reply_markup"], {"inline_keyboard": self.keys})
        self.assertIn("Лена &amp; Аня", data["text"])

    def test_ambiguous_network_failure_does_not_change_format_even_after_native_reject(self):
        for mode, chain, attempts in [
            ("native", [TimeoutError()], ["sendRichMessage"]),
            ("native", [Reply(404, "Not Found"), TimeoutError()], ["sendRichMessage", "sendPhoto"]),
            ("classic", [Reply(502, "Bad Gateway")], ["sendPhoto"]),
            ("classic", [Reply(403, "Forbidden: bot was blocked by the user")], ["sendPhoto"]),
        ]:
            with self.subTest(mode=mode, attempts=attempts):
                self.opener.reset_mock()
                self.client = self.make(mode)
                self.opener.open.side_effect = chain
                with self.assertRaises(ApiError):
                    self.send()
                self.assertEqual(self.methods(), attempts)

    def test_caption_limit_counts_utf16_not_codepoints_or_escaped_html(self):
        self.client = self.make("classic")
        s = chr(0x1F380) * 510 + "<&ab"
        self.opener.open.side_effect = [Reply(), Reply(), Reply()]
        self.send(s, short_caption="Кому: Лена", short_keyboard=self.short_keys)
        self.assertEqual(self.methods(), ["sendPhoto"])
        p = self.parts(self.reqs()[0])
        self.assertIn("&lt;&amp;ab", p["caption"].get_payload(decode=True).decode())
        self.assertEqual(json.loads(p["reply_markup"].get_payload(decode=True))["inline_keyboard"], self.keys)
        self.send(s + "!", short_caption="Кому: <Лена> & Ира", short_keyboard=self.short_keys)
        p = self.parts(self.reqs()[-1])
        self.assertEqual(self.methods()[-1], "sendPhoto")
        self.assertEqual(p["caption"].get_payload(decode=True).decode(), "<b>Кому: &lt;Лена&gt; &amp; Ира</b>")
        self.assertEqual(json.loads(p["reply_markup"].get_payload(decode=True))["inline_keyboard"], self.short_keys)
        self.send(s + "!")
        p = json.loads(self.reqs()[-1].data)
        self.assertEqual(self.methods()[-1], "sendMessage")
        self.assertIs(p["protect_content"], True)
        self.assertEqual(p["text"], chr(0x1F380) * 510 + "&lt;&amp;ab!")

    def test_nonpicture_and_native_success_ignore_classic_caption_keyboard(self):
        self.opener.open.side_effect = [Reply(), Reply()]
        self.send("а" * 1100, short_caption="короткая", short_keyboard=self.short_keys)
        p = self.parts(self.reqs()[0])
        self.assertIn("board_file", p)
        self.assertEqual(json.loads(p["reply_markup"].get_payload(decode=True))["inline_keyboard"], self.keys)
        self.client = self.make("classic")
        self.client.send_rich(617, self.plain, self.rich, self.keys, protect=True)
        self.assertEqual(self.methods(), ["sendRichMessage", "sendRichMessage"])
        self.assertIs(json.loads(self.reqs()[-1].data)["protect_content"], True)

    def test_new_stage_art_approved_but_other_paths_not(self):
        self.client = self.make("classic")
        self.opener.open.side_effect = [Reply(), Reply()]
        for name in ("plan.jpg", "wish.jpg"):
            self.photo = self.art / name
            self.photo.write_bytes(self.bytes)
            self.send()
        self.photo = self.art / "other.jpg"
        self.photo.write_bytes(self.bytes)
        with self.assertRaises(ValueError):
            self.send()
        self.assertEqual(self.methods(), ["sendPhoto", "sendPhoto"])

    def test_invalid_photo_mode_not_silently_ignored(self):
        with self.assertRaises(ConfigurationError):
            self.make("clasisc")
