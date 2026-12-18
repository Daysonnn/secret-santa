"""Public store API, atomicity across clients and invitation/privacy boundary tests."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier
import time
import unittest
from unittest.mock import patch

from santa_bot.store import MAX_OPEN_GAMES, Store, StoreError


class StoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "santa.sqlite"
        self.store = Store(self.db)
        self.game = self.store.create_game(10, "Хозяин", "Вечер")
        self.gid = self.game.id
        self.token = self.game.invite_token

    def err(self, code, operation, *args, **kwargs):
        with self.assertRaises(StoreError) as raised:
            operation(*args, **kwargs)
        self.assertEqual(raised.exception.code, code)

    def enroll(self):
        self.store.join_game(self.token, 20, "Лена")
        self.store.join_game(self.token, 30, "Ашот")

    def test_isolation_invite_replay_and_visibility(self):
        self.assertRegex(self.token, r"^[A-Za-z0-9_-]{22}$")
        self.assertNotIn(self.token, repr(self.game))
        peek = self.store.peek_invite(self.token)
        self.assertEqual((peek.owner_id, peek.invite_token, peek.member_count), (0, "", 1))
        self.assertEqual(self.store.join_game(self.token, 20, "Лена").invite_token, "")
        again = self.store.join_game(self.token, 20, "")
        self.assertEqual(again.member_count, 2)
        b = self.store.create_game(40, "Лена", "Вечер")
        self.assertNotEqual(b.invite_token, self.token)
        self.assertEqual(self.store.list_games(20), [again])
        self.assertEqual(self.store.list_games(707), [])
        for method in (self.store.get_game, self.store.get_wish, self.store.draw_game,
                       self.store.my_gift, self.store.list_members, self.store.delete_game):
            self.err("not_found", method, b.id, 20)
        self.err("not_found", self.store.peek_invite, "not-valid")
        self.err("not_found", self.store.join_game, "../wrong", 20, "Лена")
        self.err("owner_only", self.store.list_members, self.gid, 20)
        self.err("owner_only", self.store.draw_game, self.gid, 20)
        self.err("owner_only", self.store.delete_game, self.gid, 20)

    def test_casefold_name_destinations(self):
        self.store.join_game(self.token, 20, "Лена")
        self.err("name_taken", self.store.join_game, self.token, 21, "  ЛЕНА  ")
        self.store.join_game(self.token, 21, "Лена Г.")
        b = self.store.create_game(40, "Борис", "Другое")
        self.store.join_game(b.invite_token, 21, "Лена")
        self.assertEqual(self.store.get_game(self.gid, 10).member_count, 3)

    def test_confirmed_draw_is_bijection_private_and_durable(self):
        self.err("too_few", self.store.draw_game, self.gid, 10)
        self.err("not_drawn", self.store.my_gift, self.gid, 10)
        self.enroll()
        names = {m.user_id: m.display_name for m in self.store.list_members(self.gid, 10)}
        for uid, name in names.items():
            self.store.set_wish(self.gid, uid, f"книга {name}")
        self.assertTrue(self.store.draw_game(self.gid, 10))
        self.assertFalse(Store(self.db).draw_game(self.gid, 10))
        gifts = {u: Store(self.db).my_gift(self.gid, u) for u in names}
        self.assertEqual({g.display_name for g in gifts.values()}, set(names.values()))
        for uid, gift in gifts.items():
            self.assertNotEqual(names[uid], gift.display_name)
            self.assertEqual(gift.wish, f"книга {gift.display_name}")
        self.err("game_closed", self.store.join_game, self.token, 90, "Поздно")
        self.assertTrue(self.store.set_wish(self.gid, 20, "новое"))
        giver = next(uid for uid, gift in gifts.items() if gift.display_name == names[20])
        self.assertEqual(self.store.my_gift(self.gid, giver).wish, "новое")
        self.assertEqual(self.store.join_game(self.token, 20, "Лена").state, "drawn")
        self.store.clear_wish(self.gid, 20)
        self.assertEqual(self.store.get_wish(self.gid, 20), "")
        self.store.delete_game(self.gid, 10)
        self.err("not_found", self.store.peek_invite, self.token)
        with closing(sqlite3.connect(self.db)) as db:
            for table in ["games", "members", "assignments"]:
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)

    def test_mid_draw_exception_rolls_back(self):
        self.enroll()
        with patch("santa_bot.store.make_assignments", return_value={10: 20}):
            with self.assertRaises(RuntimeError):
                self.store.draw_game(self.gid, 10)
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM assignments").fetchone()[0], 0)
        self.assertEqual(self.store.get_game(self.gid, 10).state, "open")
        self.assertTrue(self.store.draw_game(self.gid, 10))

    def test_concurrent_replays_create_join_draw(self):
        def run_together(call, n=6):
            gate = Barrier(n)
            def op(_):
                gate.wait(timeout=10)
                return call()
            with ThreadPoolExecutor(max_workers=n) as pool:
                return list(pool.map(op, range(n)))
        created = run_together(lambda: self.store.create_game(70, "Дима", "Коллеги", request_id=55).id)
        self.assertEqual(len(set(created)), 1)
        self.assertEqual(run_together(lambda: self.store.join_game(self.token, 20, "Лена").member_count), [2]*6)
        self.store.join_game(self.token, 30, "Ашот")
        self.assertEqual(run_together(lambda: self.store.draw_game(self.gid, 10)).count(True), 1)

    def test_due_draw_freezes_roster_and_rules_until_worker_finishes(self):
        self.enroll()
        s, gid = self.store, self.gid
        due = int(time.time()) + 600
        s.set_draw_at(gid, 10, due)
        with patch("santa_bot.store.time.time", return_value=due):
            self.err("game_closed", s.join_game, self.token, 40, "Петя")
            self.err("draw_due", s.leave_game, gid, 20)
            self.err("draw_due", s.set_draw_at, gid, 10, None)
            self.err("draw_due", s.set_draw_at, gid, 10, due + 60)
            self.err("draw_due", s.set_exclusion, gid, 10, 10, 20)
            self.err("draw_due", s.set_rules, gid, 10, budget="200")
            self.err("draw_due", s.delete_game, gid, 10)
            self.assertEqual(s.run_due_draws(due + 1), 1)
            self.assertEqual(s.run_due_draws(due + 2), 0)
            self.assertEqual(len({s.my_gift(gid, u).display_name for u in (10, 20, 30)}), 3)
            s.delete_game(gid, 10)

    def test_limits_and_leave(self):
        self.err("owner_cannot_leave", self.store.leave_game, self.gid, 10)
        self.store.join_game(self.token, 20, "Лена")
        self.store.leave_game(self.gid, 20)
        self.assertEqual(self.store.list_games(20), [])
        with patch("santa_bot.store.MAX_MEMBERS", 1):
            self.err("game_full", self.store.join_game, self.token, 30, "Ашот")
        for i in range(MAX_OPEN_GAMES - 1):
            self.store.create_game(10, "Хозяин", str(i))
        self.err("owner_limit", self.store.create_game, 10, "Хозяин", "Лишняя")
        self.store.delete_game(self.gid, 10)
        self.assertEqual(self.store.create_game(10, "Хозяин", "Новая").member_count, 1)

    def test_input_validation(self):
        for uid in (0, -1, True, 2**64, "10"):
            self.err("invalid_input", self.store.create_game, uid, "Юзер", "Название")
        for title in (" ", "x"*65, "bad\x00name", "a\u202eb"):
            self.err("invalid_input", self.store.create_game, 1, "Юзер", title)
        self.err("invalid_input", self.store.set_wish, self.gid, 10, "x"*501)
        self.store.set_wish(self.gid, 10, "  Носки\nи кофе  ")
        self.assertEqual(self.store.get_wish(self.gid, 10), "Носки\nи кофе")

    def test_scheduled_cold_start_and_manual_race(self):
        t = int(time.time()) + 3600
        self.enroll()
        self.err("owner_only", self.store.set_draw_at, self.gid, 20, t)
        self.err("invalid_input", self.store.set_draw_at, self.gid, 10, 1)
        self.store.set_draw_at(self.gid, 10, t)
        self.assertEqual(self.store.run_due_draws(t-1), 0)
        other = Store(self.db)
        self.assertEqual(other.get_game(self.gid, 10).draw_at, t)
        gate = Barrier(2)
        def scheduled():
            gate.wait(timeout=10)
            return self.store.run_due_draws(t)
        def manual():
            gate.wait(timeout=10)
            return int(other.draw_game(self.gid, 10))
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = [pool.submit(scheduled), pool.submit(manual)]
            self.assertEqual(sum(f.result() for f in outcomes), 1)
        self.assertEqual(other.run_due_draws(t+60), 0)
        self.assertEqual(self.store.get_game(self.gid, 10).state, "drawn")
        self.assertIsNone(self.store.get_game(self.gid, 10).draw_at)

    def test_scheduled_failure_does_not_draw_when_more_people_join(self):
        t = int(time.time()) + 3600
        self.store.set_draw_at(self.gid, 10, t)
        self.assertEqual(self.store.run_due_draws(t), 0)
        failed = self.store.get_game(self.gid, 10)
        self.assertIsNone(failed.draw_at)
        self.assertTrue(failed.schedule_failed)
        self.enroll()
        self.assertEqual(self.store.run_due_draws(t+10000), 0)
        self.assertEqual(self.store.get_game(self.gid, 10).state, "open")
        self.store.set_draw_at(self.gid, 10, t+1000)
        self.assertFalse(self.store.get_game(self.gid, 10).schedule_failed)
        self.store.set_draw_at(self.gid, 10, None)
        self.assertEqual(self.store.run_due_draws(t+10000), 0)

    def test_scheduled_draw_works_without_manual_action(self):
        self.enroll()
        t = int(time.time()) + 60
        self.store.set_draw_at(self.gid, 10, t)
        self.assertEqual(Store(self.db).run_due_draws(t), 1)
        self.assertEqual(Store(self.db).run_due_draws(t), 0)
        self.assertEqual(len({self.store.my_gift(self.gid, u).display_name for u in (10, 20, 30)}), 3)

    def test_group_creation_reuse_replay_and_scope(self):
        g = self.store.create_group_game(-10050, 90, "Участник", "Обмен", request_id=55)
        self.assertEqual(self.store.peek_invite(g.invite_token).group_id, -10050)
        self.assertIsNone(self.store.get_game(self.gid, 10).group_id)
        self.assertEqual(self.store.create_group_game(-10050, 90, "Участник", "Другое", request_id=60), g)
        self.err("group_busy", self.store.create_group_game, -10050, 91, "Другой", "Новая")
        new_chat = self.store.create_group_game(-10051, 90, "Участник", "Тёзки", request_id=55)
        private = self.store.create_game(90, "Участник", "Личка", request_id=55)
        self.assertEqual(len({new_chat.id, private.id, g.id}), 3)
        for group_id in (2, 0, False, -2**64):
            self.err("invalid_input", self.store.create_group_game, group_id, 90, "X", "Y")
        self.store.join_game(g.invite_token, 91, "Лена")
        self.store.join_game(g.invite_token, 92, "Петя")
        self.store.draw_game(g.id, 90)
        replay = self.store.create_group_game(-10050, 90, "Участник", "Обмен", request_id=55)
        self.assertEqual((replay.id, replay.state), (g.id, "drawn"))
        second = self.store.create_group_game(-10050, 91, "Лена", "После праздников", request_id=56)
        self.assertNotEqual(second.id, g.id)

    def test_outbox_private_ready_only_and_stable_ack(self):
        self.enroll()
        self.store.mark_dm_ready(20)
        self.store.draw_game(self.gid, 10)
        leased = self.store.claim_delivery(1000)
        self.assertEqual((leased.game_id, leased.user_id, leased.attempt), (self.gid, 20, 1))
        self.assertIsNone(self.store.claim_delivery(1001))  # others haven't started DMs
        resumed = Store(self.db)
        self.assertTrue(resumed.finish_delivery(leased, "sent"))
        self.assertFalse(self.store.finish_delivery(leased, "sent"))
        self.assertIsNone(self.store.claim_delivery(2000))
        self.store.mark_dm_ready(10)  # may start a private chat after draw
        owner = self.store.claim_delivery(2000)
        self.assertEqual(owner.user_id, 10)
        self.assertTrue(self.store.finish_delivery(owner, "permanent"))
        self.assertIsNone(self.store.claim_delivery(5000))
        self.assertTrue(self.store.my_gift(self.gid, 10).display_name)
        self.err("invalid_input", self.store.mark_dm_ready, -10050)

    def test_retry_lease_fence_bounded_attempts(self):
        from santa_bot.store import DELIVERY_ATTEMPTS, LEASE_SECONDS
        self.enroll()
        self.store.mark_dm_ready(30)
        self.store.draw_game(self.gid, 10)
        first = self.store.claim_delivery(1000)
        second = self.store.claim_delivery(1000 + LEASE_SECONDS)
        self.assertEqual(second.user_id, first.user_id)
        self.assertNotEqual(second.claim_token, first.claim_token)
        self.assertFalse(self.store.finish_delivery(first, "permanent"))
        self.assertTrue(self.store.finish_delivery(second, "retry", retry_at=3000))
        self.assertIsNone(self.store.claim_delivery(2999))
        for attempt in range(3, DELIVERY_ATTEMPTS + 1):
            item = self.store.claim_delivery(3000)
            self.assertEqual(item.attempt, attempt)
            self.assertTrue(self.store.finish_delivery(item, "retry", retry_at=3000))
        self.assertIsNone(self.store.claim_delivery(9000))

    def test_atomic_outbox_and_concurrent_claim(self):
        self.enroll()
        for uid in (10, 20, 30):
            self.store.mark_dm_ready(uid)
        self.store.draw_game(self.gid, 10)
        gate = Barrier(8)
        def claim(_):
            gate.wait(timeout=10)
            return self.store.claim_delivery(1000)
        with ThreadPoolExecutor(max_workers=8) as pool:
            deliveries = [d for d in pool.map(claim, range(8)) if d is not None]
        self.assertEqual({d.user_id for d in deliveries}, {10, 20, 30})
        self.assertEqual(len(deliveries), 3)
        self.store.delete_game(self.gid, 10)
        for delivery in deliveries:
            self.assertFalse(self.store.finish_delivery(delivery, "sent"))
        self.assertIsNone(self.store.claim_delivery(2000))

    def test_preferences_independent_private_and_due_outbox(self):
        self.enroll()
        self.store.set_wish(self.gid, 20, "Книга")
        self.store.set_avoid(self.gid, 20, "Не дарить сладкое")
        self.store.clear_wish(self.gid, 20)
        self.assertEqual(self.store.get_avoid(self.gid, 20), "Не дарить сладкое")
        self.assertEqual(self.store.get_wish(self.gid, 20), "")
        self.err("not_found", self.store.get_avoid, self.gid, 90)
        self.store.mark_dm_ready(10)
        t = int(time.time()) + 600
        self.store.set_draw_at(self.gid, 10, t)
        self.assertEqual(self.store.run_due_draws(t), 1)
        self.assertEqual(self.store.claim_delivery(t).user_id, 10)
        gifts = [self.store.my_gift(self.gid, uid) for uid in (10, 20, 30)]
        self.assertEqual(next(g.avoid for g in gifts if g.display_name=="Лена"), "Не дарить сладкое")
        self.assertEqual(sum(bool(g.avoid) for g in gifts), 1)
        self.store.clear_avoid(self.gid, 20)
        self.assertEqual(self.store.get_avoid(self.gid, 20), "")

    def test_migrate_private_v2_without_sending_old_assignments(self):
        from santa_bot.store import _SCHEMA
        path = self.db.parent / "old.sqlite3"
        with closing(sqlite3.connect(path)) as old:
            old.executescript(_SCHEMA)
            old.execute("PRAGMA user_version=2")
            old.execute("""INSERT INTO games(id,title,owner_id,invite_token,state)
                           VALUES(200,'Старая игра',33,'legacytoken','drawn')""")
            old.executemany("INSERT INTO members(game_id,user_id,display_name) VALUES(200,?,?)",
                            [(33,"Оля"),(34,"Маша")])
            old.executemany("INSERT INTO assignments(game_id,giver,recipient) VALUES(200,?,?)",
                            [(33,34),(34,33)])
            old.commit()
        updated = Store(path)
        updated.mark_dm_ready(33)
        self.assertIsNone(updated.claim_delivery(9000))  # never blast historic draws on upgrade
        self.assertEqual((updated.my_gift(200,33).display_name,updated.my_gift(200,33).avoid), ("Маша",""))
        self.assertEqual(updated.get_game(200,33).state, "drawn")
        updated.set_wish(200, 34, "Чай")
        notice = updated.claim_delivery(9000)
        self.assertEqual((notice.user_id, notice.notice.field), (33, "wish"))
        self.assertTrue(updated.finish_delivery(notice))
        self.assertIsNone(updated.claim_delivery(9000))


if __name__ == "__main__":
    unittest.main()
