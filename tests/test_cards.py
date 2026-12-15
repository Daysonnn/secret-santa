"""Rich presentation must never change where or how a result is delivered."""
import tempfile
import unittest
from pathlib import Path

from santa_bot.app import BotApp
from santa_bot.cards import card
from santa_bot.store import Store
from tools.demo import LocalTransport


class RichCapture(LocalTransport):
    def __init__(self):
        super().__init__()
        self.edits = []

    def edit_rich(self, chat_id, message_id, text, html, keyboard=None):
        self.edits.append((chat_id, message_id, text, html))
        return {"message_id": message_id}


class CardTests(unittest.TestCase):
    def test_user_text_is_escaped(self):
        r = card("<santa>", lead="Подарок & чай", sections=(("Пожелание", "<b>без тегов</b>\nБлок"),))
        self.assertIn("&lt;santa&gt;", r.html)
        self.assertIn("Подарок &amp; чай", r.html)
        self.assertIn("&lt;b&gt;без тегов&lt;/b&gt;<br>Блок", r.html)
        self.assertIn("<b>без тегов</b>", r.plain)

    def test_navigation_edits_but_copyable_private_letter_is_always_sent_fresh(self):
        with tempfile.TemporaryDirectory() as d:
            store = Store(Path(d) / "santa.sqlite")
            tg = RichCapture()
            app = BotApp(store, tg, "LocalSantaDemoBot")
            game = store.create_game(101, "Саша", "Рождество")
            store.join_game(game.invite_token, 102, "Лера")
            store.join_game(game.invite_token, 103, "Максим")
            store.draw_game(game.id, 101)
            def callback(data, group=False, protected=False, other_chat=False):
                app.handle({"callback_query": {"id": "test", "data": data, "from": {"id": 101},
                           "message": {"chat": {"id": -123 if group else 102 if other_chat else 101,
                                                "type": "group" if group else "private"},
                                       "message_id": 321, "has_protected_content": protected}}})
            callback(f"g:{game.id}")
            self.assertEqual(len(tg.edits), 1)
            self.assertEqual(tg.edits[0][:2], (101, 321))
            self.assertIn("<h3>", tg.edits[0][3])
            callback(f"gift:{game.id}", group=True)
            callback(f"gift_full:{game.id}", other_chat=True)
            self.assertEqual(tg.sent, [])
            callback(f"gift:{game.id}", protected=True)
            self.assertFalse(tg.sent[-1]["protected"])
            self.assertEqual(tg.sent[-1]["to"], 101)
            self.assertIn("<h3>✉️ Кому ты даришь:", tg.sent[-1]["rich_html"])
            callback(f"g:{game.id}", protected=True)
            self.assertEqual(len(tg.edits), 1)
            with self.assertRaises(ValueError):
                app.show(-123, card("Личная карточка"), private=True)
            with self.assertRaises(ValueError):
                app.show(-123, card("Личная очередь"), once=True)
            store.close()

    def test_artwork_is_only_on_intended_rendered_screens(self):
        from tools.demo import run
        group, organizer, letter = run()
        self.assertEqual(group["photo"], "invite")
        self.assertEqual(organizer["photo"], "plan")
        self.assertEqual(letter["photo"], "letter")
        self.assertIn("<hr>", letter["rich_html"])
        self.assertNotIn("Кому ты даришь", group["text"])

    def test_invite_shows_budget_before_join_and_new_home_has_relevant_primary(self):
        from tools.demo import Conversation
        with tempfile.TemporaryDirectory() as d:
            store = Store(Path(d) / "santa.sqlite")
            tg = RichCapture()
            app = BotApp(store, tg, "LocalSantaDemoBot")
            ui = Conversation(app)
            ui.send(102, "Лера", "/start")
            self.assertEqual(tg.sent[-1]["keyboard"][0][0]["text"], "Добавить в группу")
            game = store.create_game(101, "Саша", "Рождество")
            store.set_rules(game.id, 101, budget="1300 ₽", exchange_date="2030-12-29")
            ui.send(102, "Лера", "/start g_" + game.invite_token)
            self.assertEqual(store.list_games(102), [])
            self.assertIn("1300 ₽", tg.sent[-1]["text"])
            self.assertIn("29.12.2030", tg.sent[-1]["text"])
            ui.press(102, "Лера", "j:" + game.invite_token)
            self.assertIn("Ты в игре", tg.sent[-1]["text"])
            ui.send(102, "Лера", "/start g_" + game.invite_token)
            self.assertIn("Ты в игре", tg.sent[-1]["text"])
            ui.send(102, "Лера", "/start")
            self.assertEqual(tg.sent[-1]["keyboard"][0][0]["text"], "Открыть игру")
            self.assertEqual(tg.sent[-1]["keyboard"][0][0]["callback_data"], f"g:{game.id}")
            store.close()

    def test_preview_illustrated_letter_requires_no_game_and_stays_private(self):
        from tools.demo import Conversation
        with tempfile.TemporaryDirectory() as d:
            store = Store(Path(d) / "santa.sqlite")
            tg = RichCapture()
            app = BotApp(store, tg, "LocalSantaDemoBot")
            ui = Conversation(app)
            ui.send(101, "Саша", "/preview", group=True)
            self.assertFalse(tg.sent)
            ui.send(101, "Саша", "/preview")
            ui.press(101, "Саша", "preview:letter")
            self.assertFalse(tg.sent[-1]["protected"])
            self.assertEqual(tg.sent[-1]["photo"], "letter")
            self.assertIn("Вымышленный результат", tg.sent[-1]["text"])
            self.assertEqual(store.list_games(101), [])
            store.close()
