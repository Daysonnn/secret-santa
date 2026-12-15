"""Public group/private delivery integration through real Telegram update handling."""
from pathlib import Path
import tempfile
import time
import unittest

from santa_bot.app import BotApp
from santa_bot.store import Store
from santa_bot.telegram import ApiError
from tools.demo import Conversation, LocalTransport, run


class AppTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name) / "santa.sqlite")
        self.addCleanup(self.store.close)
        self.now = int(time.time())
        self.io = LocalTransport()
        self.app = BotApp(self.store, self.io, "LocalSantaDemoBot", clock=lambda: self.now)
        self.ui = Conversation(self.app)

    def test_group_settings_manual_and_private_delivery(self):
        group, organizer, recipient = run()
        self.assertIn("Открыть приглашение", group["keyboard"][0][0]["text"])
        self.assertIn("4 участника", organizer["text"])
        self.assertIn("Что хочет получить", recipient["text"])
        self.assertIn("Что не хочет получить", recipient["text"])
        self.assertNotIn("Кому ты даришь", group["text"])

    def test_forwarded_invitation_can_be_accepted_without_group_admin(self):
        self.ui.send(101, "Саша", "/santa", group=True)
        game = self.store.list_games(101)[0]
        self.ui.press(101, "Саша", f"publish:{game.id}")
        self.ui.send(101, "Саша", "/santa", group=True)
        self.assertEqual(len(self.store.list_games(101)), 1)
        self.ui.send(105, "Олег", "/start g_" + game.invite_token)
        self.ui.press(105, "Олег", "j:" + game.invite_token)
        self.assertEqual(self.store.list_games(105)[0].id, game.id)

    def test_timed_draw_queues_copyable_private_letters_and_keeps_failed_one_accessible(self):
        self.ui.send(101, "Саша", "/santa", group=True)
        game = self.store.list_games(101)[0]
        self.ui.press(101, "Саша", f"publish:{game.id}")
        for uid, name in ((101, "Саша"), (102, "Лера"), (103, "Максим"), (104, "Соня")):
            self.ui.send(uid, name, "/start g_" + game.invite_token)
            self.ui.press(uid, name, "j:" + game.invite_token)
        due = self.now + 180
        self.store.set_draw_at(game.id, 101, due)
        # Also cover a text-only transport, whose send_once default protects content.
        self.io.send_rich = None
        original_send = self.io.send_once
        attempts = []
        def send(uid, text, keyboard=None, *, protect=True):
            attempts.append(uid)
            if uid == 104:
                raise ApiError(403)
            return original_send(uid, text, keyboard, protect=protect)
        self.io.send_once = send
        self.now = due - 1
        self.app.tick()
        self.app.flush_deliveries()
        self.assertEqual(attempts, [])
        self.now = due
        self.app.tick()
        self.app.tick()
        for _ in range(3):
            self.app.flush_deliveries()
        self.assertCountEqual(attempts, [101, 102, 103, 104])
        letters = [m for m in self.io.sent if "Кому ты даришь:" in m["text"]]
        self.assertCountEqual([m["to"] for m in letters], [101, 102, 103])
        self.assertTrue(all(not m["protected"] for m in letters))
        self.ui.press(104, "Соня", f"gift:{game.id}")
        self.assertEqual(self.io.sent[-1]["to"], 104)
        self.assertFalse(self.io.sent[-1]["protected"])
        self.assertNotIn("Кому ты даришь", self.io.sent[0]["text"])

    def test_navigation_cancels_pending_wish_in_other_game(self):
        a = self.store.create_game(101, "Саша", "Игра А")
        b = self.store.create_game(101, "Саша", "Игра Б")
        self.ui.press(101, "Саша", f"wish_edit:{a.id}")
        self.ui.press(101, "Саша", f"wish:{b.id}")
        self.ui.send(101, "Саша", "Не записывай это в игру А")
        self.assertEqual(self.store.get_wish(a.id, 101), "")
        self.assertEqual(self.store.get_wish(b.id, 101), "")


if __name__ == "__main__":
    unittest.main()
