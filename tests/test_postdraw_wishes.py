"""Private post-draw changes through real handlers, SQLite and an offline Telegram."""
from contextlib import closing
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from santa_bot.app import BotApp
from santa_bot.store import DELIVERY_ATTEMPTS, LEASE_SECONDS, Store, StoreError
from santa_bot.telegram import ApiError
from tools.demo import Conversation, LocalTransport


class PostDrawWishes(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "wishes.sqlite"
        self.store = self.enterContext(closing(Store(self.path)))
        self.io = LocalTransport()
        self.now = 2_000_000_000
        self.app = BotApp(self.store, self.io, "LocalSantaDemoBot", clock=lambda: self.now + self.ui.n * 2)
        self.ui = Conversation(self.app)
        self.names = {101: "Саша", 102: "Лера", 103: "Максим", 104: "Ольга"}
        game = self.store.create_group_game(-123, 101, "Саша", "Зима <2026>")
        self.gid = game.id
        for uid, name in self.names.items():
            self.store.join_game(game.invite_token, uid, name)

    def labels(self):
        return {b["text"]: b["callback_data"] for row in self.io.sent[-1]["keyboard"] for b in row}

    def pairs(self):
        return {uid: self.store.my_gift(self.gid, uid).display_name for uid in self.names}

    def draw(self):
        for uid in self.names:
            self.store.mark_dm_ready(uid)
        self.ui.press(101, "Саша", f"confirm:{self.gid}")
        self.ui.press(101, "Саша", self.labels()["Распределить имена"])
        self.app.flush_deliveries()
        letters = [m for m in self.io.sent if "Кому ты даришь:" in m["text"]]
        self.assertCountEqual([m["to"] for m in letters], self.names)
        self.assertTrue(all(not m["protected"] for m in letters))
        self.io.sent.clear()
        # The organizer is neither endpoint in this test, regardless of the random draw.
        pairs = self.pairs()
        self.giver = next(uid for uid, name in pairs.items() if uid != 101 and name != self.names[101])
        self.recipient = next(uid for uid, name in self.names.items() if name == pairs[self.giver])

    def flush_one(self, verb, label="Хочу получить"):
        before = len(self.io.sent)
        self.app.flush_deliveries()
        self.app.flush_deliveries()
        self.assertEqual(len(self.io.sent), before+1)
        message = self.io.sent[-1]
        self.assertEqual(message["to"], self.giver)
        self.assertFalse(message["protected"])
        self.assertIn(verb, message["text"])
        self.assertIn(label, message["text"])
        self.assertIn("Зима &lt;2026&gt;", message["rich_html"])
        self.assertNotIn(self.names[self.recipient], str(message))
        self.assertEqual(self.labels(), {"Открыть письмо": f"gift_full:{self.gid}"})
        return message

    def test_private_flow_and_old_notice_opens_latest_letter(self):
        self.draw()
        before = self.pairs()
        uid = self.recipient
        name = self.names[uid]
        self.ui.send(uid, name, "/games")
        self.ui.press(uid, name, self.labels()["Зима <2026>"])
        self.ui.press(uid, name, self.labels()["Добавить пожелания"])
        self.ui.press(uid, name, self.labels()["Хочу получить"])
        self.ui.send(uid, name, "Кофе в зёрнах")
        self.assertFalse(self.io.sent[-1]["protected"])
        self.assertTrue(all(m["to"] == uid for m in self.io.sent))
        self.assertNotIn("Кофе", str(self.flush_one("добавил")))
        button = self.labels()["Открыть письмо"]

        self.ui.press(uid, name, f"g:{self.gid}")
        self.ui.press(uid, name, self.labels()["Мои пожелания"])
        self.ui.press(uid, name, self.labels()["Хочу получить"])
        self.ui.send(uid, name, "  Кофе в зе\u0308рнах  ")
        self.assertIn("Без изменений", self.io.sent[-1]["text"])
        self.assertIsNone(self.store.claim_delivery(self.now))
        self.ui.press(uid, name, self.labels()["Хочу получить"])
        self.ui.send(uid, name, "Редкая <книга>")
        self.assertNotIn("Редкая", str(self.flush_one("изменил")))
        self.ui.press(self.giver, self.names[self.giver], button)
        self.assertFalse(self.io.sent[-1]["protected"])
        self.assertIn("Редкая &lt;книга&gt;", self.io.sent[-1]["rich_html"])
        self.assertNotIn("Кофе", self.io.sent[-1]["text"])
        self.ui.press(101, "Саша", f"members:{self.gid}:0")
        self.assertIn("1 из 4", self.io.sent[-1]["text"])
        self.assertNotIn("Редкая", str(self.io.sent[-1]))
        self.assertEqual(self.pairs(), before)

    def test_avoid_editor_clear_and_repeat(self):
        self.draw()
        uid = self.recipient
        name = self.names[uid]
        for verb, value in (("добавил", "Духи"), ("изменил", "Свечи"), ("удалил", "")):
            self.ui.press(uid, name, f"wish:{self.gid}")
            self.ui.press(uid, name, self.labels()["Лучше не дарить"])
            if value:
                self.ui.send(uid, name, value)
            else:
                self.ui.press(uid, name, self.labels()["Очистить поле"])
            notice = self.flush_one(verb, "Лучше не дарить")
            self.assertNotIn("Свечи", str(notice))
            self.assertNotIn("Духи", str(notice))
            self.assertEqual(self.store.my_gift(self.gid, self.giver).avoid, value)
        self.ui.press(uid, name, f"avoid_clear:{self.gid}")
        self.assertIsNone(self.store.claim_delivery(self.now))

    def test_no_group_no_outsider_no_cross_game_and_no_deleted_game(self):
        self.draw()
        other = self.store.create_game(self.recipient, "Игрок", "Вторая игра")
        self.ui.press(self.recipient, "Игрок", f"wish_edit:{self.gid}", group=True)
        self.ui.press(900, "Чужой", f"wish_edit:{self.gid}")
        self.assertFalse(self.app.pending)
        with self.assertRaisesRegex(StoreError, "not_found"):
            self.store.set_wish(self.gid, 900, "Запрещено")
        self.store.set_wish(other.id, self.recipient, "Другая игра")
        self.assertIsNone(self.store.claim_delivery(self.now))
        self.store.set_wish(self.gid, self.recipient, "Секрет")
        self.store.delete_game(self.gid, 101)
        self.assertIsNone(self.store.claim_delivery(self.now))
        self.assertEqual(self.store.get_wish(other.id, self.recipient), "Другая игра")
        self.ui.press(self.giver, "Даритель", f"gift_full:{self.gid}")
        self.assertNotIn("Секрет", str(self.io.sent))

    def test_deferred_dm_and_initial_result_precede_notice_after_restart(self):
        self.store.draw_game(self.gid, 101)
        name = self.pairs()[103]
        uid = next(uid for uid, n in self.names.items() if n == name)
        self.store.set_wish(self.gid, uid, "Новинка")
        self.assertIsNone(self.store.claim_delivery(self.now))
        self.store.mark_dm_ready(103)
        letter = self.store.claim_delivery(self.now)
        self.assertIsNone(letter.notice)
        self.assertIsNone(self.store.claim_delivery(self.now))
        self.store.finish_delivery(letter, "retry", retry_at=self.now+30)
        with closing(Store(self.path)) as restored:
            self.assertIsNone(restored.claim_delivery(self.now+29))
            app = BotApp(restored, self.io, "LocalSantaDemoBot", clock=lambda: self.now+30)
            app.flush_deliveries()
        first, second = self.io.sent
        self.assertEqual([first["to"], second["to"]], [103, 103])
        self.assertIn("Кому ты даришь", first["text"])
        self.assertIn("добавил", second["text"])
        self.assertNotIn("Новинка", str(second))

    def test_429_preserves_backoff_and_does_not_repeat_the_draw(self):
        self.draw()
        self.store.set_wish(self.gid, self.recipient, "Книга")
        with patch.object(self.io, "send_once", side_effect=ApiError(429, 30)):
            self.assertEqual(self.app.flush_deliveries(), 30.0)
        self.store.set_wish(self.gid, self.recipient, "Кофе")
        self.now += 29
        self.app.flush_deliveries()
        self.assertFalse(self.io.sent)
        self.now += 1
        self.flush_one("добавил")
        self.assertEqual(self.store.my_gift(self.gid, self.giver).wish, "Кофе")

    def test_coalesce_and_do_not_lose_edits_in_flight_or_ack_stale_tokens(self):
        self.draw()
        key = self.gid, self.recipient
        self.store.set_wish(*key, "Чай")
        self.store.clear_wish(*key)
        self.assertIsNone(self.store.claim_delivery(self.now))
        self.store.set_wish(*key, "Книга")
        first = self.store.claim_delivery(self.now)
        self.store.set_wish(*key, "Журнал")
        self.assertIsNone(self.store.claim_delivery(self.now))
        self.assertTrue(self.store.finish_delivery(first))
        second = self.store.claim_delivery(self.now)
        self.assertTrue(second.notice.was_filled)
        self.assertFalse(self.store.finish_delivery(first))
        claimed = self.store.claim_delivery(self.now+LEASE_SECONDS)
        self.assertFalse(self.store.finish_delivery(second))
        self.assertTrue(self.store.finish_delivery(claimed))
        self.assertIsNone(self.store.claim_delivery(self.now+LEASE_SECONDS))

    def test_new_value_during_final_attempt_has_its_own_retry_budget(self):
        self.draw()
        self.store.set_avoid(self.gid, self.recipient, "Духи")
        for attempt in range(1, DELIVERY_ATTEMPTS+1):
            notice = self.store.claim_delivery(self.now)
            self.assertEqual(notice.attempt, attempt)
            if attempt == DELIVERY_ATTEMPTS:
                self.store.set_avoid(self.gid, self.recipient, "Сладкое")
            self.assertTrue(self.store.finish_delivery(notice, "retry", retry_at=self.now+30))
            self.assertIsNone(self.store.claim_delivery(self.now+29))
            self.now += 30
        fresh = self.store.claim_delivery(self.now)
        self.assertEqual(fresh.attempt, 1)
        self.assertTrue(self.store.finish_delivery(fresh, "permanent"))
        self.assertIsNone(self.store.claim_delivery(self.now+LEASE_SECONDS))

    def test_existing_v5_draw_survives_additive_upgrade_without_rebroadcast(self):
        self.draw()
        before = self.pairs()
        # Reconstruct the v5 schema immediately before this feature.
        with self.store._transaction(write=True) as db:
            db.execute("DROP TABLE wish_notices")
        with closing(Store(self.path)) as restored:
            with closing(restored._connect()) as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 5)
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
            self.assertIsNone(restored.claim_delivery(self.now))
            restored.set_wish(self.gid, self.recipient, "Домик")
        self.flush_one("добавил")
        self.assertEqual(before, self.pairs())

    def test_editor_open_before_scheduled_draw_and_owner_is_also_a_participant(self):
        self.ui.press(101, "Саша", f"wish_edit:{self.gid}")
        self.store.set_draw_at(self.gid, 101, self.now + 300)
        self.now += 300
        self.app.tick()
        self.giver = next(uid for uid, name in self.pairs().items() if name == "Саша")
        self.recipient = 101
        self.store.mark_dm_ready(self.giver)
        self.app.flush_deliveries()
        self.io.sent.clear()
        self.ui.send(101, "Саша", "Термокружка")
        self.flush_one("добавил")
        self.assertEqual(self.store.my_gift(self.gid, self.giver).wish, "Термокружка")
