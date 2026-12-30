"""
Decides whether one version is slower than another from timings that were taken in turns.

Each round gives one pair, so slow moments of the machine hit both sides. The estimate is the Hodges-Lehmann median
of the ratios and the interval is the exact one of the Wilcoxon signed-rank test. Neither assumes a normal
distribution. From 15 rounds on, one round that went wrong cannot move an end of the interval to its own value.
"""

from dataclasses import dataclass
import math
import statistics

CONFIDENCE = 0.99  # High, because a report has a dozen rows and one wrong alarm in it would be one too many.


@dataclass
class Comparison:
    base: float  # Median over the rounds.
    head: float
    ratio: float  # head / base
    low: float
    high: float
    verdict: str


def min_rounds(confidence=CONFIDENCE):
    """The fewest pairs that can support an interval at this confidence."""
    return math.ceil(math.log2(2 / (1 - confidence)) - 1e-9)


def rank_sum_counts(n):
    """In how many of the 2**n sign patterns the ranks 1..n with a plus add up to 0, 1, 2, ..."""
    counts = [1]
    for rank in range(1, n + 1):
        counts = [
            (counts[total] if total < len(counts) else 0) + (counts[total - rank] if total >= rank else 0)
            for total in range(len(counts) + rank)
        ]
    return counts


def interval(differences, confidence=CONFIDENCE):
    """The Hodges-Lehmann estimate of the middle of the differences, and its exact confidence interval."""
    n = len(differences)
    if n < min_rounds(confidence):
        raise ValueError(f"{confidence:.0%} confidence needs at least {min_rounds(confidence)} rounds, not {n}")
    averages = sorted((differences[i] + differences[j]) / 2 for i in range(n) for j in range(i, n))
    # Leave out as many averages at each end as the error allows.
    allowed, seen, skipped = (1 - confidence) / 2 * 2 ** n, 0, 0
    for count in rank_sum_counts(n):
        seen += count
        if seen > allowed * (1 + 1e-9):
            break
        skipped += 1
    return statistics.median(averages), averages[skipped - 1], averages[-skipped]


def compare(base, head, margin, confidence=CONFIDENCE):
    """Compares paired times. A change within the margin (0.1 for 10%) does not matter."""
    middle, low, high = (math.exp(x) for x in interval([math.log(h / b) for b, h in zip(base, head, strict=True)], confidence))
    if 1 / (1 + margin) <= low and high <= 1 + margin:
        verdict = "same"
    elif low > 1:
        verdict = "slower"
    elif high < 1:
        verdict = "faster"
    else:
        verdict = "unclear"
    return Comparison(statistics.median(base), statistics.median(head), middle, low, high, verdict)
