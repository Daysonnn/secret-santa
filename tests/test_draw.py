"""Exact small-space coverage rather than flaky statistical frequency tests."""

import itertools
import unittest
from unittest.mock import patch

from santa_bot.draw import (
    MAX_CONSTRAINED,
    MAX_PARTICIPANTS,
    DrawError,
    ImpossibleDraw,
    make_assignments,
)


def valid_permutations(ids, exclusions=()):
    blocked = set(exclusions)
    return {
        p for p in itertools.permutations(ids)
        if all(g != r and (g, r) not in blocked for g, r in zip(ids, p))
    }


class DrawTests(unittest.TestCase):
    def assert_covers_ranks(self, ids, blocked=()):
        expected = valid_permutations(ids, blocked)
        actual = set()
        # Exhaust every rank admitted by a single uniform randomness draw.
        with patch("santa_bot.draw.randbelow") as entropy:
            for rank in range(len(expected)):
                entropy.return_value = rank
                result = make_assignments(ids, blocked)
                entropy.assert_called_once_with(len(expected))
                entropy.reset_mock()
                actual.add(tuple(result[g] for g in ids))
        self.assertEqual(expected, actual)

    def test_exact_unconstrained_distribution(self):
        for size in range(2, 8):
            with self.subTest(size=size):
                self.assert_covers_ranks([3 * i + 101 for i in range(size)])

    def test_four_people_nine_legal_outcomes(self):
        ids = (9, 4, 17, 91)
        self.assertEqual(len(valid_permutations(ids)), 9)
        self.assert_covers_ranks(ids)

    def test_exact_constrained_distributions(self):
        ids = (30, 60, 10, 90, 50)
        for blocked in (
            ((30, 90),),
            ((30, 90), (90, 30)),
            ((30, 30), (10, 50), (10, 50)),
            ((90, 50), (60, 10), (50, 90), (50, 10), (50, 60)),
        ):
            with self.subTest(blocked=blocked):
                self.assert_covers_ranks(ids, blocked)

    def test_hall_conflict_uses_no_entropy(self):
        # Both 1 and 2 can give only to 3: every giver still has an option.
        with patch("santa_bot.draw.randbelow") as entropy:
            with self.assertRaises(ImpossibleDraw):
                make_assignments([1, 2, 3, 4], [(1, 2), (1, 4), (2, 1), (2, 4)])
            entropy.assert_not_called()

    def test_capacity_bounds(self):
        n = MAX_PARTICIPANTS
        ids = list(range(1, n + 1))
        saved = ids.copy()
        result = make_assignments(iter(ids), [(1, 1)])
        self.assertEqual(ids, saved)
        self.assertEqual(set(result), set(ids))
        self.assertEqual(set(result.values()), set(ids))
        self.assertTrue(all(g != r for g, r in result.items()))
        n = MAX_CONSTRAINED
        result = make_assignments(range(1, n + 1), [(1, 2)])
        self.assertNotEqual(result[1], 2)
        self.assertEqual(set(result.values()), set(range(1, n + 1)))

    def test_limit_errors(self):
        for ids, ex in (
            (itertools.count(1), ()),
            (range(1, MAX_CONSTRAINED + 2), [(1, 2)]),
            ([1, 2, 3], itertools.repeat((1, 1))),
        ):
            with self.assertRaises(DrawError):
                make_assignments(ids, ex)

    def test_rejects_bad_inputs(self):
        for ids, exclusions in (
            ([], ()), ([7], ()), ([1, 2, 2], ()), ([1, True], ()),
            ([1, 0], ()), ([1, -1], ()), ([1, 2.0], ()),
            ([1, 2], [(1, 9)]), ([1, 2], [(True, 2)]),
            ([1, 2], [(1, 2, 3)]), ([1, 2], ["12"]),
        ):
            with self.subTest(ids=ids, exclusions=exclusions):
                with self.assertRaises(DrawError):
                    make_assignments(ids, exclusions)
