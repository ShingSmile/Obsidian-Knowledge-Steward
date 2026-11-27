"""Statistical primitives for T09: confidence bounds and paired comparisons.

Pure Python, no numpy/scipy (task card constraint): the exact Clopper-Pearson
upper bound and the exact McNemar test are both built on one small, numerically
stable helper -- a forward recurrence for the binomial pmf that never forms a
raw binomial coefficient (``math.comb(n, k)`` overflows a Python float once
``n`` runs into the low thousands; the recurrence below only ever multiplies
values that stay inside ``[0, 1]``, so it has no such ceiling).

See the design doc's §7.6 ("统计上怎么报才诚实") for why these exist: a count
of zero errors is not the same claim as "no errors can happen", and comparing
two systems' error *rates* is weaker evidence than comparing them on the same
samples, paired.
"""
from __future__ import annotations

from collections.abc import Sequence
import random


def _binom_cdf_le(k: int, n: int, p: float) -> float:
    """``P(X <= k)`` for ``X ~ Binomial(n, p)``.

    Computed via the forward recurrence ``pmf(i) = pmf(i-1) * (n-i+1)/i *
    p/(1-p)``, starting from ``pmf(0) = (1-p)**n``. This only ever holds
    actual probabilities (values in ``[0, 1]``), never a bare binomial
    coefficient, so it stays accurate for ``n`` far larger than
    ``math.comb(n, n // 2)`` could survive being cast to a ``float``.
    """
    if k < 0:
        return 0.0
    if k >= n:
        return 1.0
    if p <= 0.0:
        return 1.0
    if p >= 1.0:
        return 0.0

    term = (1.0 - p) ** n
    total = term
    ratio = p / (1.0 - p)
    for i in range(1, k + 1):
        term *= ratio * (n - i + 1) / i
        total += term
    return min(total, 1.0)


def clopper_pearson_upper(k: int, n: int, alpha: float = 0.05) -> float:
    """Exact one-sided Clopper-Pearson upper confidence bound.

    ``k`` is the number of "events" (e.g. harmful errors) observed among
    ``n`` trials; the return value ``p_U`` satisfies
    ``P(Binomial(n, p_U) <= k) == alpha``, i.e. it is the largest true rate
    still compatible with having observed ``k`` or fewer events at the
    ``1 - alpha`` confidence level (design doc §7.6: "0 个错误不等于没有
    错误"). Found by bisection on ``_binom_cdf_le``, which is monotonically
    decreasing in ``p`` -- the same root the inverse-Beta formula
    ``BetaInv(1 - alpha; k + 1, n - k)`` would give, without needing a beta
    quantile implementation.

    ``k == n`` (every trial was an event) has no finite upper bound below
    1.0 and returns ``1.0`` directly, skipping the search.
    """
    if n <= 0:
        raise ValueError(f"n must be positive, got {n}")
    if k < 0 or k > n:
        raise ValueError(f"k must be between 0 and n ({n}), got {k}")
    if not 0.0 < alpha < 1.0:
        raise ValueError(f"alpha must be in (0, 1), got {alpha}")
    if k == n:
        return 1.0

    lo, hi = 0.0, 1.0
    for _ in range(100):  # 2**-100 of the unit interval is far past float precision
        mid = (lo + hi) / 2.0
        if _binom_cdf_le(k, n, mid) > alpha:
            lo = mid
        else:
            hi = mid
    return hi


def mcnemar_exact(b: int, c: int) -> float:
    """Exact (binomial-based) two-sided McNemar test p-value.

    ``b`` and ``c`` are the two discordant-pair counts for a pair of
    systems scored on the same samples (``b`` = system A right, system B
    wrong; ``c`` = the reverse -- the caller decides which is which, the
    test is symmetric in ``b``/``c``). Under the null of no difference,
    each discordant pair is a fair coin flip, so this is exactly
    ``binom.test(min(b, c), b + c, 0.5)``'s two-sided p-value: twice the
    smaller tail, capped at 1.0 (the cap only bites when ``b == c``, where
    doubling the central tail would otherwise exceed 1).

    ``b == c == 0`` (no discordant pairs at all, i.e. the two systems never
    disagreed on this sample) returns ``1.0``: there is no evidence of a
    difference because there is no information either way.
    """
    if b < 0 or c < 0:
        raise ValueError(f"b and c must be non-negative, got b={b}, c={c}")
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    tail = _binom_cdf_le(k, n, 0.5)
    return min(1.0, 2.0 * tail)


def bootstrap_diff_ci(
    a: list[int],
    b: list[int],
    *,
    iters: int = 10000,
    seed: int,
    confidence: float = 0.95,
) -> tuple[float, float]:
    """Percentile-bootstrap CI for ``mean(a) - mean(b)`` on paired samples.

    ``a`` and ``b`` must be the same length and paired by index (the same
    underlying sample judged by two systems/annotators, e.g. one 0/1 entry
    per candidate pair for "did this system get it right"). Each of
    ``iters`` resamples draws ``len(a)`` indices with replacement (the
    *same* indices for ``a`` and ``b``, preserving the pairing) and records
    the resampled mean difference; the returned interval is the
    ``confidence``-level central percentile interval of that distribution
    (design doc §7.6: "用自助法算差值的置信区间" as an alternative to
    comparing bare averages).

    Implemented for M1 so it is ready for M3's B-vs-C comparison (task card
    "任务级取舍与理由"); M1's own CLIs do not call this yet, since M1 only
    ever scores one run/system at a time.
    """
    if len(a) != len(b):
        raise ValueError(f"a and b must be the same length (paired), got {len(a)} and {len(b)}")
    n = len(a)
    if n == 0:
        return (0.0, 0.0)
    if not 0.0 < confidence < 1.0:
        raise ValueError(f"confidence must be in (0, 1), got {confidence}")

    rng = random.Random(seed)
    diffs: list[float] = []
    for _ in range(iters):
        idx = [rng.randrange(n) for _ in range(n)]
        mean_a = sum(a[i] for i in idx) / n
        mean_b = sum(b[i] for i in idx) / n
        diffs.append(mean_a - mean_b)

    diffs.sort()
    tail = (1.0 - confidence) / 2.0
    lower = _percentile(diffs, tail)
    upper = _percentile(diffs, 1.0 - tail)
    return (lower, upper)


def _percentile(sorted_values: Sequence[float], fraction: float) -> float:
    """Linear-interpolation percentile of an already-sorted sequence."""
    if len(sorted_values) == 1:
        return sorted_values[0]
    position = fraction * (len(sorted_values) - 1)
    lower_index = int(position)
    upper_index = min(lower_index + 1, len(sorted_values) - 1)
    weight = position - lower_index
    return sorted_values[lower_index] * (1.0 - weight) + sorted_values[upper_index] * weight
