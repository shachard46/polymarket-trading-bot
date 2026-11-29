"""Agent directive trials: per agent in an A/B trial, Brier(p) - Brier(q) and 7d price move toward p per arm.

Pure functions over ledger rows (field ``agent_arms``: ``{agent: "new"|"old"}`` on research rows) and price-watch rows.
"""

from __future__ import annotations

from typing import Any

from orchestrator.stats import groups as g
from orchestrator.stats.calc import _num
from orchestrator.stats.price_watch import FULL_GROUP, _cluster, _latest, _mean_ci, _split_noisy, _value_stat

ARMS = ("new", "old")
CHECKPOINT = "7d"


def _arm(row: dict[str, Any], agent: str) -> str | None:
    arm = (row.get("agent_arms") or {}).get(agent)
    return arm if arm in ARMS else None


def agent_trial_stats(rows: list[dict[str, Any]], pw_rows: list[dict[str, Any]] | None = None) -> dict[str, dict[str, Any]]:
    """``{agent: {arm: {n, clusters, brier_diff, ci, toward: {n, clusters, mean, ci}}}}`` (empty without trial rows).

    ``brier_diff`` = mean of ``(p-y)^2 - (q-y)^2`` over resolved full-research markets (negative = better than the
    market), ``ci`` its 90% cluster CI by event. ``toward`` is the 7d price-watch move toward p (clean rows only).
    """
    agents = sorted({a for r in rows for a in (r.get("agent_arms") or {})})
    if not agents:
        return {}
    res = g.resolutions(rows)
    latest = g._latest_by_group(rows)
    by_market = g._latest_by_market(rows)
    clean, _ = _split_noisy(_latest(pw_rows or []))
    out: dict[str, dict[str, Any]] = {}
    for agent in agents:
        per: dict[str, Any] = {}
        for arm in ARMS:
            items = [
                ((_num(r["p"]) - res[m]) ** 2 - (g._q_of(r) - res[m]) ** 2, g._cluster_of(r), m)
                for (m, grp), r in latest.items() if grp == FULL_GROUP and _arm(r, agent) == arm
            ]
            stat = _value_stat(items)
            mean, ci = stat["mean"], stat["ci"]
            tw = [r for r in clean if r.get("group") == FULL_GROUP and r.get("checkpoint") == CHECKPOINT
                  and _arm(by_market.get(r["market_id"]) or {}, agent) == arm]
            per[arm] = {
                "n": stat["n"], "clusters": stat["clusters"], "brier_diff": mean, "ci": ci,
                "toward": _value_stat([(_num(r["toward"]), _cluster(r), r["market_id"]) for r in tw]),
            }
        out[agent] = per
    return out
