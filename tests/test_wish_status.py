import unittest

from santa_bot.app import BotApp
from santa_bot.store import Store, StoreError
from test_group_roster import GroupTransport
from tools.demo import Conversation


class WishStatusTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.io = GroupTransport()
        self.app = BotApp(self.store, self.io, "LocalSantaDemoBot", clock=lambda: 1_800_000_000 + self.ui.n * 3)
        self.ui = Conversation(self.app)

    def test_group_card_updates_on_save_and_clear_but_never_shows_text_publicly(self):
        game = self.store.create_group_game(-123, 101, "Саша", "Друзья", draft=True)
        self.ui.press(101, "Саша", f"publish:{game.id}")
        self.ui.press(102, "Лера", f"j:{game.invite_token}")
        self.app.sync_cards()
        self.assertIn("Пока нет: Саша, Лера", self.io.owner_edits[-1][3])
        self.assertIn("Пожелания 0/2", self.io.owner_edits[-1][3])
        public_edits = len(self.io.edits)

        self.ui.press(102, "Лера", f"avoid_edit:{game.id}")
        self.ui.send(102, "Лера", "Секретное пожелание")
        self.app.sync_cards()
        self.assertIn("Заполнили: Лера", self.io.owner_edits[-1][3])
        self.assertIn("Пожелания 1/2", self.io.owner_edits[-1][3])
        self.assertIn('<li><input type="checkbox" checked>Лера</li>', self.io.owner_edits[-1][4])
        self.assertIn('<li><input type="checkbox">Саша</li>', self.io.owner_edits[-1][4])
        self.assertNotIn("Секретное пожелание", self.io.owner_edits[-1][4])
        self.assertEqual(len(self.io.edits), public_edits)
        self.assertFalse(any("Пожелания" in m["text"] for m in self.io.sent if m["to"] < 0))

        before = len(self.io.owner_edits)
        self.store.set_wish(game.id, 102, "Другое пожелание")
        self.store.clear_avoid(game.id, 102)
        self.app.sync_cards()
        self.assertEqual(len(self.io.owner_edits), before)

        self.ui.press(102, "Лера", f"wish_clear:{game.id}")
        self.app.sync_cards()
        self.assertIn("Пока нет: Саша, Лера", self.io.owner_edits[-1][3])

    def test_full_list_has_status_on_later_pages_and_is_owner_only(self):
        game = self.store.create_game(101, "Саша", "Друзья")
        for uid in range(102, 113):
            self.store.join_game(game.invite_token, uid, f"Гость {uid}" if uid != 111 else "<Лера & Саша>")
        self.store.set_wish(game.id, 112, "Секрет")
        self.store.set_wish(game.id, 111, " \n ")
        self.ui.press(101, "Саша", f"members:{game.id}:8")
        message = self.io.sent[-1]
        self.assertIn("Заполнили: Гость 112", message["text"])
        self.assertIn('<li><input type="checkbox" checked>Гость 112</li>', message["rich_html"])
        self.assertIn('<li><input type="checkbox">&lt;Лера &amp; Саша&gt;</li>', message["rich_html"])
        self.assertNotIn("✅", message["text"] + message["rich_html"])
        self.assertNotIn("◻", message["text"] + message["rich_html"])
        self.assertIn("1 из 12", message["text"])
        self.assertNotIn("Секрет", message["rich_html"])
        self.ui.press(112, "Гость 112", f"members:{game.id}:8")
        self.assertNotIn("Лера & Саша", self.io.sent[-1]["text"])
        with self.assertRaisesRegex(StoreError, "owner_only"):
            self.store.list_wish_statuses(game.id, 112)

    def test_group_button_does_not_send_the_roster_even_for_owner(self):
        game = self.store.create_group_game(-123, 101, "Саша", "Друзья")
        self.ui.press(101, "Саша", f"members:{game.id}:0", group=True)
        self.assertFalse(self.io.sent)
        self.assertEqual(self.io.answers[-1][1], "Открой личный чат с ботом.")
