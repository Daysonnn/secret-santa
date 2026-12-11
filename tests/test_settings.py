"""Public Store APIs only, for game rules, bilateral exclusions and privacy."""

from pathlib import Path
import tempfile
import time
import unittest

from santa_bot.settings import Rules
from santa_bot.store import Store, StoreError


class SettingsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "santa.db"
        self.s = Store(self.path)
        self.addCleanup(self.s.close)
        self.game = self.s.create_game(1, "Участник 1", "Декабрь")
        self.g = self.game.id

    def add(self, *users):
        for uid in users:
            self.s.join_game(self.game.invite_token, uid, f"Участник {uid}")

    def code(self, code, operation, *args, **kwargs):
        with self.assertRaises(StoreError) as error:
            operation(*args, **kwargs)
        self.assertEqual(error.exception.code, code)

    def test_partial_update_date_parsing_clear_and_persistence(self):
        self.add(2)
        self.assertEqual(self.s.get_rules(self.g, 2), Rules())
        self.s.set_rules(self.g, 1, budget=" 500–1000 ₽ ", exchange_date="29.02.2028")
        self.assertEqual(self.s.get_rules(self.g, 2), Rules("500–1000 ₽", "2028-02-29"))
        self.s.set_rules(self.g, 1, budget="до 1500 ₽")
        self.s.set_rules(self.g, 1, exchange_date="")
        with self.subTest("restart"):
            other = Store(self.path)
            self.addCleanup(other.close)
            self.assertEqual(other.get_rules(self.g, 1), Rules("до 1500 ₽", ""))
        self.s.set_rules(self.g, 1, budget=" ")
        self.assertEqual(self.s.get_rules(self.g, 2), Rules())

    def test_validation_atomic(self):
        self.s.set_rules(self.g, 1, budget="100 ₽", exchange_date="2027-01-03")
        for dt in ("2027-02-29", "31.04.2026", "20261220", "2026-1-2", "в декабре", "2030-01-01T10:00"):
            self.code("invalid_input", self.s.set_rules, self.g, 1, budget="999 ₽", exchange_date=dt)
        for budget in ("x"*81, "первая\nвторая", "100\u202e000 ₽", 123):
            self.code("invalid_input", self.s.set_rules, self.g, 1, budget=budget)
        self.assertEqual(self.s.get_rules(self.g, 1), Rules("100 ₽", "2027-01-03"))

    def test_authorization_and_cross_room(self):
        self.add(2, 3)
        second = self.s.create_game(5, "Хозяин", "Вторая")
        self.code("not_found", self.s.get_rules, second.id, 1)
        self.code("not_found", self.s.set_rules, second.id, 1, budget="X")
        self.code("owner_only", self.s.set_rules, self.g, 2, exchange_date="")
        self.code("owner_only", self.s.list_exclusions, self.g, 2)
        self.code("owner_only", self.s.set_exclusion, self.g, 2, 1, 3)
        self.code("not_found", self.s.set_exclusion, self.g, 1, 2, 5)
        self.code("invalid_input", self.s.set_exclusion, self.g, 1, 2, 2)
        self.code("invalid_input", self.s.set_exclusion, self.g, 1, True, 2)
        self.code("invalid_input", self.s.set_exclusion, self.g, 1, 1, 2, "yes")
        self.assertEqual(self.s.list_exclusions(self.g, 1), [])

    def test_exclusion_replay_cascade_and_room_isolation(self):
        self.add(2, 3)
        other = self.s.create_game(1, "Хозяин", "Вторая")
        self.s.join_game(other.invite_token, 2, "Друг")
        self.s.set_exclusion(self.g, 1, 2, 1)
        self.s.set_exclusion(self.g, 1, 1, 2)
        self.assertEqual(self.s.list_exclusions(self.g, 1), [(1, 2)])
        self.assertEqual(self.s.list_exclusions(other.id, 1), [])
        self.s.set_exclusion(self.g, 1, 2, 1, False)
        self.s.set_exclusion(self.g, 1, 1, 2, False)
        self.assertEqual(self.s.list_exclusions(self.g, 1), [])
        self.s.set_exclusion(self.g, 1, 1, 2)
        self.s.leave_game(self.g, 2)
        self.assertEqual(self.s.list_exclusions(self.g, 1), [])
        self.add(2)
        self.assertEqual(self.s.list_exclusions(self.g, 1), [])

    def test_made_draw_honors_both_directions_and_freezes_rules(self):
        self.add(2, 3, 4)
        self.s.set_rules(self.g, 1, budget="800 ₽")
        self.s.set_exclusion(self.g, 1, 1, 2)
        self.s.set_exclusion(self.g, 1, 3, 4)
        self.assertTrue(self.s.draw_game(self.g, 1))
        for g in range(1, 5):
            gift = self.s.my_gift(self.g, g).display_name
            self.assertIn(gift, {"Участник 3", "Участник 4"} if g < 3 else {"Участник 1", "Участник 2"})
        self.code("game_closed", self.s.set_rules, self.g, 1, budget="новый")
        self.code("game_closed", self.s.set_exclusion, self.g, 1, 1, 2, False)
        self.assertEqual(self.s.get_rules(self.g, 3), Rules("800 ₽", ""))

    def test_infeasible_manual_and_scheduled_draw_remain_recoverable(self):
        self.add(2)
        # With two members it is useful to configure this before others have joined.
        self.s.set_exclusion(self.g, 1, 1, 2)
        self.add(3)
        self.code("impossible_draw", self.s.draw_game, self.g, 1)
        self.code("not_drawn", self.s.my_gift, self.g, 1)
        due = int(time.time()) + 3600
        self.s.set_draw_at(self.g, 1, due)
        self.assertEqual(self.s.run_due_draws(due), 0)
        after = self.s.get_game(self.g, 1)
        self.assertTrue(after.schedule_failed)
        self.assertIsNone(after.draw_at)
        self.assertEqual(after.state, "open")
        self.s.set_exclusion(self.g, 1, 1, 2, False)
        self.assertTrue(self.s.draw_game(self.g, 1))

    def test_capacity_checks_both_when_joining_and_when_adding_rule(self):
        self.add(*range(2, 17))
        self.s.set_exclusion(self.g, 1, 1, 2)
        self.code("exclusions_limit", self.s.join_game, self.game.invite_token, 17, "Участник 17")
        self.s.set_exclusion(self.g, 1, 1, 2, False)
        self.add(17)
        self.code("exclusions_limit", self.s.set_exclusion, self.g, 1, 2, 3)
        self.assertEqual(self.s.list_exclusions(self.g, 1), [])
