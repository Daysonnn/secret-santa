"""Public storage behavior and additive, reversible SQL query tuning."""
from contextlib import closing
from pathlib import Path
import tempfile
import unittest

from santa_bot.store import LEASE_SECONDS, Store, StoreError


class SqliteAuditTests(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(self.temp) / "santa.sqlite"
        self.store = self.enterContext(closing(Store(self.path)))

    def test_existing_v4_migrates_with_no_rebroadcast(self):
        g = self.store.create_group_game(-44, 1, "Аня", "Вечер", request_id=55)
        for uid, name in ((2, "Олег"), (3, "Даша")):
            self.store.join_game(g.invite_token, uid, name)
        self.store.set_rules(g.id, 1, budget="500 ₽")
        self.store.set_wish(g.id, 2, "Книга")
        self.store.set_avoid(g.id, 3, "Свеча")
        self.store.mark_dm_ready(1)
        self.store.draw_game(g.id, 1)
        before = self.store.my_gift(g.id, 1)
        lease = self.store.claim_delivery(1000)
        self.assertTrue(self.store.finish_delivery(lease))
        # The release before this one uses these tables/values and no FK lookup index.
        with closing(self.store._connect()) as db:
            db.execute("DROP INDEX group_requests_game")
            db.execute("ALTER TABLE games DROP COLUMN publication")
            db.execute("PRAGMA user_version=4")
        with closing(Store(self.path)) as restored:
            self.assertEqual(restored.my_gift(g.id, 1), before)
            self.assertEqual(restored.get_game(g.id, 1).publication, "live")
            self.assertEqual(restored.get_preferences(g.id, 3), ("", "Свеча"))
            self.assertEqual(restored.get_rules(g.id, 1).budget, "500 ₽")
            self.assertIsNone(restored.claim_delivery(1001))
            self.assertEqual(restored.create_group_game(-44, 1, "Аня", "Повтор", request_id=55).id, g.id)
            with closing(restored._connect()) as db:
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(db.execute("PRAGMA trusted_schema").fetchone()[0], 0)
                self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
                self.assertTrue(any(row[1] == "group_requests_game" for row in db.execute("PRAGMA index_list(group_requests)")))

    def test_bounded_pages_preserve_membership_order_and_filter(self):
        self.assertFalse(self.store.has_memberships(99))
        games, drawn = [], []
        for i in range(10):
            g = self.store.create_game(i+1, "Первый", f"Обмен {i}")
            self.store.join_game(g.invite_token, 99, "Второй")
            games.insert(0, g.id)
            if i % 2:
                self.store.join_game(g.invite_token, 100+i, "Третий")
                self.store.draw_game(g.id, i+1)
                drawn.insert(0, g.id)
        self.assertTrue(self.store.has_memberships(99))
        for flag, ids in ((False, games), (True, drawn)):
            rows = self.store.list_games_page(99, limit=3, offset=2, drawn_only=flag)
            self.assertEqual([r.id for r in rows], ids[2:5])
            self.assertTrue(all(not r.invite_token for r in rows))
        self.assertEqual(self.store.list_games_page(1010, limit=1), [])
        with self.assertRaises(StoreError):
            self.store.list_games_page(99, limit=101)
        with self.assertRaises(StoreError):
            self.store.get_preferences(games[0], 1010)

    def test_lease_recovery_priority_preserves_old_claim_fence(self):
        g = self.store.create_game(1, "Раз", "Дом")
        self.store.join_game(g.invite_token, 2, "Два")
        self.store.join_game(g.invite_token, 3, "Три")
        for u in (1, 2, 3):
            self.store.mark_dm_ready(u)
        self.store.draw_game(g.id, 1)
        a = self.store.claim_delivery(1000)
        b = self.store.claim_delivery(1000 + LEASE_SECONDS)
        self.assertEqual(a.user_id, b.user_id)
        self.assertFalse(self.store.finish_delivery(a))
        self.assertTrue(self.store.finish_delivery(b))
        self.assertNotEqual(b.user_id, self.store.claim_delivery(1000 + LEASE_SECONDS).user_id)

    def test_candidate_plans_do_not_sort_full_queue(self):
        with closing(self.store._connect()) as db:
            for query in (self.store._EXPIRED_DELIVERY, self.store._WAITING_DELIVERY):
                plan = [r[3] for r in db.execute("EXPLAIN QUERY PLAN " + query, (100,))]
                self.assertTrue(any("INDEX" in step for step in plan), plan)
                self.assertFalse(any("TEMP B-TREE" in step for step in plan), plan)
