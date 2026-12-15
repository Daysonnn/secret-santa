"""Presentation contracts: hierarchy changes without touching the rules of play."""
import tempfile
import unittest
from pathlib import Path

from santa_bot.app import BotApp
from santa_bot.cards import classic_caption, with_art
from santa_bot.store import Store
from tools.demo import Conversation, LocalTransport


class DesignIterations(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = Store(directory / "santa.sqlite")
        self.addCleanup(self.store.close)
        self.io = LocalTransport()
        self.app = BotApp(self.store, self.io, "LocalSantaDemoBot")
        self.ui = Conversation(self.app)
        self.ui.send(101, "Саша", "/santa", group=True)
        self.game = self.store.list_games(101)[0]
        self.ui.press(101, "Саша", f"publish:{self.game.id}")

    def card(self):
        return self.io.sent[-1]

    def test_group_opens_invitation_without_committing_the_guest(self):
        self.assertEqual(next(x for x in self.io.sent if x["to"] < 0 and x.get("photo") == "invite")["keyboard"][0][0]["text"], "Открыть приглашение")
        self.ui.send(102, "Лера", "/start g_" + self.game.invite_token)
        self.assertEqual(self.card()["keyboard"][0][0]["text"], "Участвовать")
        self.assertFalse(self.store.list_games(102))

    def test_only_utility_artwork_is_placed_below_its_native_heading(self):
        h = "<h3>Заголовок</h3>"
        copy = h + "<p>Основное</p>"
        for key in ("plan", "wish"):
            self.assertTrue(with_art(copy, key).startswith(h + "<img"))
        for key in ("invite", "letter"):
            self.assertTrue(with_art(copy, key).startswith("<img"))

    def test_empty_wishlist_does_not_repeat_placeholder_and_remains_optional(self):
        gid = self.game.id
        self.ui.press(101, "Саша", f"wish:{gid}")
        self.assertIn("необязательны", self.card()["text"])
        self.assertNotIn("Не указано", self.card()["text"])
        self.assertFalse(self.card()["protected"])
        self.store.set_wish(gid, 101, "<чай> & кофе")
        self.ui.press(101, "Саша", f"wish:{gid}")
        self.assertIn("&lt;чай&gt; &amp; кофе", self.card()["rich_html"])
        self.assertNotIn("Лучше не дарить", self.card()["text"])

    def test_recipient_name_is_first_in_full_and_short_forms(self):
        for uid, name in ((102, "Лера"), (103, "Максим")):
            self.store.join_game(self.game.invite_token, uid, name)
        self.store.draw_game(self.game.id, 101)
        card, _ = self.app.gift_card(101, self.game.id)
        self.assertTrue(card.plain.startswith("✉️ Кому ты даришь:"))
        self.assertTrue(card.short_caption.startswith(card.plain.splitlines()[0]))
        self.assertNotIn("<blockquote>", card.html)

    def test_classic_labels_survive_without_interpreting_user_markup(self):
        out = classic_caption("Игра <3\n\nБюджет: <b>10</b>\nВручение: & потом\nХочу получить:\n<a>чай</a>")
        self.assertIn("<b>Игра &lt;3</b>", out)
        self.assertIn("<b>Бюджет:</b> &lt;b&gt;10&lt;/b&gt;", out)
        self.assertIn("<b>Вручение:</b> &amp; потом", out)
        self.assertIn("<b>Хочу получить:</b>\n&lt;a&gt;чай&lt;/a&gt;", out)


    def test_prompts_turn_examples_into_real_rich_blocks_without_art(self):
        for callback, example in (
            ("new", "Новый год дома"),
            (f"wish_edit:{self.game.id}", "Кофе в зёрнах"),
            (f"budget:{self.game.id}", "1500–2000 ₽"),
            (f"handoff:{self.game.id}", "31.12.2026"),
            (f"schedule:{self.game.id}", "31.12.2026 18:00"),
        ):
            with self.subTest(callback=callback):
                self.ui.press(101, "Саша", callback)
                self.assertIn(f"<code>{example}</code>", self.card()["rich_html"])
                self.assertIn(f"Пример: {example}", self.card()["text"])
                self.assertNotIn("photo", self.card())
