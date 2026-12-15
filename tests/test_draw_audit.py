"""Fairness and real callback contracts for the sparse exclusion optimization."""
import itertools
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from santa_bot.app import BotApp
from santa_bot.draw import _sparse_counter, make_assignments
from santa_bot.store import Store
from tools.demo import Conversation, LocalTransport


class DrawAuditTests(unittest.TestCase):
    def test_sparse_suffix_counts_against_independent_enumeration(self):
        # Non-contiguous endpoints, overlapping rows/columns, a 2-cycle and a
        # 3-cycle each exercise different intersections with the diagonal.
        n = 6
        patterns = (
            [(0, 5)],
            [(1, 4), (4, 1)],
            [(0, 4), (3, 5), (1, 5), (3, 4)],
            [(1, 2), (2, 4), (4, 1), (0, 2)],
            [(0, 2), (2, 0), (3, 5), (5, 3)],
            [(0, 1), (1, 0), (2, 3), (3, 2), (4, 5), (5, 4)],
            [(0, 1), (1, 0), (1, 2), (2, 1), (2, 4), (4, 2), (3, 5), (5, 3)],
        )
        for forbidden in patterns:
            extras = [0] * n
            for i, j in forbidden:
                extras[i] |= 1 << j
            counter = _sparse_counter(n, extras)
            for used in range(1 << n):
                free = [j for j in range(n) if not used & (1 << j)]
                rows = range(used.bit_count(), n)
                want = sum(all(i != j and (i, j) not in forbidden
                               for i, j in zip(rows, order))
                           for order in itertools.permutations(free))
                with self.subTest(forbidden=forbidden, used=used):
                    self.assertEqual(counter(used), want)

    def test_same_rank_yields_same_lexicographic_assignment_on_either_route(self):
        ids = (510, 93, 80, 57, 300)  # rank order is by input positions, not ID values
        # Cross the sparse / dense threshold by exactly one directed constraint.
        pairs = ((510, 80), (80, 510), (57, 300), (300, 57), (510, 93))
        for edges in (pairs[:4], pairs):
            valid = [order for order in itertools.permutations(ids)
                     if all(i != j and (i, j) not in edges for i, j in zip(ids, order))]
            self.assertTrue(valid)
            with patch("santa_bot.draw.randbelow") as entropy:
                for rank, expected in enumerate(valid):
                    entropy.return_value = rank
                    outcome = make_assignments(ids, edges)
                    self.assertEqual(tuple(outcome[i] for i in ids), expected)
                    entropy.assert_called_once_with(len(valid))
                    entropy.reset_mock()

    def test_larger_draw_switches_routes_without_changing_ranks(self):
        ids = tuple(range(1, 17))
        for couples in (3, 4):
            blocked = [(a, b) for i in range(1, 2 * couples + 1, 2)
                       for a, b in ((i, i + 1), (i + 1, i))]
            for nth in (lambda n: 0, lambda n: n // 2, lambda n: n - 1):
                with patch("santa_bot.draw._sparse_counter", wraps=_sparse_counter) as quick:
                    with patch("santa_bot.draw.randbelow", side_effect=nth) as sparse_rank:
                        optimized = make_assignments(ids, blocked)
                    quick.assert_called_once()
                with patch("santa_bot.draw._sparse_edge_limit", return_value=0):
                    with patch("santa_bot.draw.randbelow", side_effect=nth) as dense_rank:
                        dense = make_assignments(ids, blocked)
                self.assertEqual(sparse_rank.call_args_list, dense_rank.call_args_list)
                self.assertEqual(optimized, dense)

    def test_many_exclusions_do_not_expand_sparse_counter(self):
        ids = tuple(range(1, 17))
        blocked = [(a, b) for i in range(1, 11, 2)
                   for a, b in ((i, i + 1), (i + 1, i))]
        with patch("santa_bot.draw._sparse_counter", side_effect=AssertionError("too many terms")):
            result = make_assignments(ids, blocked)
        self.assertTrue(all(result[a] != b for a, b in blocked))

    def test_full_size_manual_draw_from_offline_bot_callback(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "santa.sqlite")
            self.addCleanup(store.close)
            io = LocalTransport()
            app = BotApp(store, io, "LocalSantaDemoBot")
            ui = Conversation(app)
            ids = list(range(101, 117))
            people = {i: f"Участник {i}" for i in ids}
            g = store.create_game(ids[0], people[ids[0]], "Обмен")
            for uid in ids:
                store.join_game(g.invite_token, uid, people[uid])
                store.mark_dm_ready(uid)
            excluded = [(ids[0], ids[-1]), (ids[2], ids[8])]
            for first, second in excluded:
                store.set_exclusion(g.id, ids[0], first, second, enabled=True)
            ui.press(ids[0], people[ids[0]], f"confirm:{g.id}")
            button = io.sent[-1]["keyboard"][0][0]["callback_data"]
            ui.press(ids[0], people[ids[0]], button)
            for _ in range(6):
                app.flush_deliveries()
            recipients = {uid: store.my_gift(g.id, uid).display_name for uid in ids}
            self.assertEqual(set(recipients.values()), set(people.values()))
            self.assertTrue(all(recipients[uid] != people[uid] for uid in ids))
            for first, second in excluded:
                self.assertNotEqual(recipients[first], people[second])
                self.assertNotEqual(recipients[second], people[first])
            letters = [m for m in io.sent if "Кому ты даришь:" in m["text"]]
            self.assertTrue(all(not m["protected"] for m in letters))
            self.assertEqual(len(letters), len(ids))
            self.assertEqual({m["to"] for m in letters}, set(ids))
