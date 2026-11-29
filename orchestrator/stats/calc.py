"""Pure maths over numbers: Brier, log-loss, bootstrap CI, calibration buckets."""

from __future__ import annotations

import math
import random
from collections import defaultdict
from typing import Any

_EPS = 1e-6


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def brier(preds: list[float], outcomes: list[int]) -> float:
    return sum((p - y) ** 2 for p, y in zip(preds, outcomes)) / len(preds)


def _brier_or_none(preds: list[float], ys: list[int]) -> float | None:
    return brier(preds, ys) if ys else None


def _brier_group(pairs: list[tuple[float, int]]) -> tuple[int, float | None]:
    """``(n, Brier)`` of ``(prediction, outcome)`` pairs; Brier is ``None`` when empty."""
    return len(pairs), _brier_or_none([p for p, _ in pairs], [y for _, y in pairs])


def log_loss(preds: list[float], outcomes: list[int]) -> float:
    total = 0.0
    for p, y in zip(preds, outcomes):
        p = min(max(p, _EPS), 1 - _EPS)
        total -= math.log(p) if y else math.log(1 - p)
    return total / len(preds)


def _cluster_sums(values: list[float], clusters: list[Any] | None) -> list[tuple[float, int]]:
    """``(sum, count)`` per cluster; with no clusters every value is its own cluster."""
    if clusters is None:
        return [(v, 1) for v in values]
    acc: dict[Any, list[float]] = defaultdict(lambda: [0.0, 0])
    for v, c in zip(values, clusters):
        acc[c][0] += v
        acc[c][1] += 1
    return [(s, int(n)) for s, n in acc.values()]


def _resampled_mean(cells: list[tuple[float, int]], rng: random.Random) -> float:
    k = len(cells)
    tot = cnt = 0.0
    for _ in range(k):
        s, n = cells[rng.randrange(k)]
        tot += s
        cnt += n
    return tot / cnt


def _ci90(draws: list[float]) -> tuple[float, float]:
    draws.sort()
    n = len(draws)
    return draws[int(0.05 * n)], draws[min(int(0.95 * n), n - 1)]


def bootstrap_diff_ci(
    triples: list[tuple[float, float, int]], clusters: list[Any] | None = None,
    n_boot: int = 1000, seed: int = 0,
) -> tuple[float, float]:
    """90% bootstrap CI of Brier(p) - Brier(q); negative means the model beats the market.

    ``clusters`` (one label per triple, e.g. the event id) makes the resample draw whole clusters, so
    sibling markets of one event do not count as independent evidence; ``None`` resamples rows.
    """
    rng = random.Random(seed)
    cells = _cluster_sums([((p - y) ** 2 - (q - y) ** 2) for p, q, y in triples], clusters)
    return _ci90([_resampled_mean(cells, rng) for _ in range(n_boot)])


def bootstrap_two_sample_diff_ci(
    a: list[float], b: list[float], clusters_a: list[Any] | None = None,
    clusters_b: list[Any] | None = None, n_boot: int = 1000, seed: int = 0,
) -> tuple[float, float]:
    """90% CI of ``mean(a) - mean(b)``; each sample resampled on its own (by cluster when given).

    Used to compare two versions on per-market values such as the paired Brier(p) - Brier(q) diff.
    """
    rng = random.Random(seed)
    ca, cb = _cluster_sums(a, clusters_a), _cluster_sums(b, clusters_b)
    return _ci90([_resampled_mean(ca, rng) - _resampled_mean(cb, rng) for _ in range(n_boot)])


def calibration_table(triples: list[tuple[float, float, int]]) -> list[dict[str, Any]]:
    buckets: dict[int, list[tuple[float, int]]] = defaultdict(list)
    for p, _q, y in triples:
        buckets[min(int(p * 10), 9)].append((p, y))
    return [
        {
            "bucket": f"{b * 10}-{b * 10 + 10}%",
            "n": len(v),
            "mean_p": sum(p for p, _ in v) / len(v),
            "hit_rate": sum(y for _, y in v) / len(v),
        }
        for b, v in sorted(buckets.items())
    ]
