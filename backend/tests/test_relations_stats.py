"""Tests for T09: statistical primitives (backend/app/relations/stats.py).

No fixtures from disk at all here -- every number below is either a literal
from the design doc (§7.6, kept outside this repo) or hand-computed in the test
itself (see each test's docstring/comment for the arithmetic).
"""
from __future__ import annotations

import random
import unittest

from app.relations.stats import bootstrap_diff_ci, clopper_pearson_upper, mcnemar_exact


class ClopperPearsonUpperDesignDocTests(unittest.TestCase):
    """Acceptance point 1: the three design-doc §7.6 numbers, error < 1e-3."""

    def test_zero_of_50_matches_design_doc_0_0582(self) -> None:
        self.assertAlmostEqual(clopper_pearson_upper(0, 50), 0.0582, delta=1e-3)

    def test_zero_of_100_matches_design_doc_0_0295(self) -> None:
        self.assertAlmostEqual(clopper_pearson_upper(0, 100), 0.0295, delta=1e-3)

    def test_zero_of_300_matches_design_doc_0_0099(self) -> None:
        self.assertAlmostEqual(clopper_pearson_upper(0, 300), 0.0099, delta=1e-3)


class ClopperPearsonUpperBehaviorTests(unittest.TestCase):
    def test_k_equals_n_returns_one(self) -> None:
        self.assertEqual(clopper_pearson_upper(50, 50), 1.0)

    def test_upper_bound_increases_with_more_observed_errors(self) -> None:
        # Same n=50: more observed errors can only push the plausible-rate
        # ceiling up, never down.
        bound_0 = clopper_pearson_upper(0, 50)
        bound_1 = clopper_pearson_upper(1, 50)
        bound_5 = clopper_pearson_upper(5, 50)
        self.assertLess(bound_0, bound_1)
        self.assertLess(bound_1, bound_5)

    def test_smaller_alpha_demands_a_wider_bound(self) -> None:
        # Higher confidence (smaller alpha = 1 - confidence) must not
        # shrink the bound: 99% confidence needs a wider ceiling than 95%.
        bound_95 = clopper_pearson_upper(0, 50, alpha=0.05)
        bound_99 = clopper_pearson_upper(0, 50, alpha=0.01)
        self.assertLess(bound_95, bound_99)

    def test_matches_closed_form_for_zero_errors(self) -> None:
        # For k=0 the Clopper-Pearson upper bound has a closed form,
        # 1 - alpha**(1/n) (Beta(1, n)'s quantile function); cross-check the
        # bisection against it well past the card's 1e-3 requirement.
        for n in (10, 37, 263):
            expected = 1.0 - 0.05 ** (1.0 / n)
            self.assertAlmostEqual(clopper_pearson_upper(0, n), expected, delta=1e-6)

    def test_rejects_non_positive_n(self) -> None:
        with self.assertRaises(ValueError):
            clopper_pearson_upper(0, 0)

    def test_rejects_k_out_of_range(self) -> None:
        with self.assertRaises(ValueError):
            clopper_pearson_upper(-1, 10)
        with self.assertRaises(ValueError):
            clopper_pearson_upper(11, 10)

    def test_rejects_bad_alpha(self) -> None:
        with self.assertRaises(ValueError):
            clopper_pearson_upper(0, 10, alpha=0.0)
        with self.assertRaises(ValueError):
            clopper_pearson_upper(0, 10, alpha=1.0)


class McNemarExactHandCalculatedTests(unittest.TestCase):
    """Acceptance point 2: hand-calculated small samples.

    Under the null (each discordant pair is a fair coin flip), the exact
    two-sided p-value is ``2 * P(Binomial(n, 0.5) <= min(b, c))``:
      - b=1, c=9 (n=10): P(X<=1 | n=10,p=.5) = (C(10,0)+C(10,1))/2**10
        = 11/1024 = 0.0107421875; doubled = 0.021484375.
      - b=2, c=8 (n=10): P(X<=2) = (1+10+45)/1024 = 56/1024 = 0.0546875;
        doubled = 0.109375.
    """

    def test_b1_c9_matches_hand_calculation(self) -> None:
        self.assertAlmostEqual(mcnemar_exact(1, 9), 0.021484375, places=9)

    def test_b2_c8_matches_hand_calculation(self) -> None:
        self.assertAlmostEqual(mcnemar_exact(2, 8), 0.109375, places=9)

    def test_is_symmetric_in_b_and_c(self) -> None:
        self.assertEqual(mcnemar_exact(1, 9), mcnemar_exact(9, 1))
        self.assertEqual(mcnemar_exact(2, 8), mcnemar_exact(8, 2))

    def test_no_discordant_pairs_returns_one(self) -> None:
        self.assertEqual(mcnemar_exact(0, 0), 1.0)

    def test_equal_discordant_counts_returns_one(self) -> None:
        # Perfectly symmetric disagreement (b == c) is exactly what the null
        # predicts, so there is no evidence of a difference: p == 1.0, not
        # merely "large".
        self.assertEqual(mcnemar_exact(3, 3), 1.0)

    def test_rejects_negative_counts(self) -> None:
        with self.assertRaises(ValueError):
            mcnemar_exact(-1, 2)
        with self.assertRaises(ValueError):
            mcnemar_exact(2, -1)


class BootstrapDiffCiTests(unittest.TestCase):
    def test_identical_paired_lists_give_an_exact_zero_width_ci(self) -> None:
        # a[i] == b[i] for every i, so every resample (which draws the same
        # indices for both lists, preserving the pairing) has mean_a ==
        # mean_b exactly: the CI must collapse to (0.0, 0.0), not just
        # "near" zero, regardless of seed or iters.
        a = [1, 0, 1, 0, 1]
        b = [1, 0, 1, 0, 1]
        lower, upper = bootstrap_diff_ci(a, b, iters=200, seed=1)
        self.assertEqual((lower, upper), (0.0, 0.0))

    def test_all_ones_vs_all_zeros_gives_an_exact_ci_of_one(self) -> None:
        # Every resample's mean_a is 1.0 and mean_b is 0.0 (no variance
        # possible), so the CI must collapse to exactly (1.0, 1.0).
        a = [1, 1, 1, 1, 1]
        b = [0, 0, 0, 0, 0]
        lower, upper = bootstrap_diff_ci(a, b, iters=200, seed=7)
        self.assertEqual((lower, upper), (1.0, 1.0))

    def test_matches_hand_replayed_rng_for_a_single_iteration(self) -> None:
        # With iters=1 there is exactly one resample, so the result is
        # pinned by replaying the same random.Random(seed) draws by hand:
        # random.Random(42).randrange(4) four times gives [0, 0, 2, 1]
        # (verified once with the stdlib and hardcoded here); against
        # a=[1,0,1,0], b=[0,1,0,1] that resample is
        # mean_a=(1+1+1+0)/4=0.75, mean_b=(0+0+0+1)/4=0.25, diff=0.5.
        rng = random.Random(42)
        n = 4
        expected_idx = [rng.randrange(n) for _ in range(n)]
        self.assertEqual(expected_idx, [0, 0, 2, 1])  # pin the stdlib's own behavior too

        a = [1, 0, 1, 0]
        b = [0, 1, 0, 1]
        result = bootstrap_diff_ci(a, b, iters=1, seed=42)
        self.assertEqual(result, (0.5, 0.5))

    def test_same_seed_is_deterministic(self) -> None:
        a = [1, 0, 1, 1, 0, 0, 1, 0]
        b = [0, 0, 1, 0, 0, 1, 1, 1]
        first = bootstrap_diff_ci(a, b, iters=500, seed=123)
        second = bootstrap_diff_ci(a, b, iters=500, seed=123)
        self.assertEqual(first, second)

    def test_lower_is_never_greater_than_upper(self) -> None:
        a = [1, 0, 1, 1, 0, 0, 1, 0, 1, 1]
        b = [0, 0, 1, 0, 0, 1, 1, 1, 0, 0]
        lower, upper = bootstrap_diff_ci(a, b, iters=1000, seed=99)
        self.assertLessEqual(lower, upper)
        self.assertGreaterEqual(lower, -1.0)
        self.assertLessEqual(upper, 1.0)

    def test_empty_lists_return_zero_width_zero_ci(self) -> None:
        self.assertEqual(bootstrap_diff_ci([], [], iters=100, seed=1), (0.0, 0.0))

    def test_mismatched_lengths_raise(self) -> None:
        with self.assertRaises(ValueError):
            bootstrap_diff_ci([1, 0], [1], iters=10, seed=1)

    def test_rejects_bad_confidence(self) -> None:
        with self.assertRaises(ValueError):
            bootstrap_diff_ci([1, 0], [0, 1], iters=10, seed=1, confidence=1.0)


if __name__ == "__main__":
    unittest.main()
