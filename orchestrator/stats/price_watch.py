"""Price-watch statistics: early signal from later market prices (pure functions over price_watch.jsonl rows).

Rows follow the contract written by ``orchestrator/price_watch.py`` (one row per market, group and checkpoint).
Noisy markets are left out of every table and counted on their own line.
"""

from __future__ import annotations

import random
from typing import Any

from orchestrator.stats.calc import _ci90, _cluster_sums, _num, _resampled_mean, bootstrap_diff_ci, brier
from orchestrator.stats.groups import FULL_GROUP

CHECKPOINTS = ("1d", "3d", "7d", "14d", "pre_end")
FILTERED_CHECKPOINTS = ("3d", "7d", "14d", "pre_end")
RESEARCHED_GROUPS = (FULL_GROUP, "quick_skip", "shadow")
BASELINE_GROUP = FULL_GROUP
MIN_CLUSTERS_NOTE = 10  # below this many clusters a CI says little; rendered as a note


def _is_filtered(g: str) -> bool:
    return g == "triage_reject" or g.startswith("gate_reject:")


def _cluster(r: dict[str, Any]) -> str:
    return str(r.get("event_id") or r.get("market_id"))


def _mean_ci(values: list[float], clusters: list[str], n_boot: int = 1000) -> tuple[float, tuple[float, float]]:
    """Mean and 90% cluster-bootstrap CI (whole clusters resampled)."""
    cells = _cluster_sums(values, clusters)
    rng = random.Random(0)
    return sum(values) / len(values), _ci90([_resampled_mean(cells, rng) for _ in range(n_boot)])


def _value_stat(items: list[tuple[float, str, str]]) -> dict[str, Any]:
    """Stat of ``(value, cluster, market)``: n markets, n clusters, mean and CI."""
    out: dict[str, Any] = {"n": len({m for *_, m in items}), "clusters": len({c for _, c, _ in items}),
                           "mean": None, "ci": None}
    if items:
        out["mean"], out["ci"] = _mean_ci([v for v, _, _ in items], [c for _, c, _ in items])
    return out


def _latest(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One row per (market, group, checkpoint): the one of the newest anchor."""
    best: dict[tuple, dict[str, Any]] = {}
    for r in rows:
        if not r.get("market_id") or r.get("checkpoint") not in CHECKPOINTS:
            continue
        k = (r["market_id"], r.get("group"), r["checkpoint"])
        if k not in best or str(r.get("anchor_ts")) >= str(best[k].get("anchor_ts")):
            best[k] = r
    return list(best.values())


def _split_noisy(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    clean = [r for r in rows if not r.get("noisy")]
    noisy_markets = {(r["market_id"], r.get("group")) for r in rows if r.get("noisy")}
    return clean, len(noisy_markets)


def _researched(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for g in RESEARCHED_GROUPS:
        per: dict[str, Any] = {}
        for cp in CHECKPOINTS:
            sel = [r for r in rows if r.get("group") == g and r["checkpoint"] == cp and _num(r.get("toward")) is not None]
            if not sel:
                continue
            tw = [(_num(r["toward"]), _cluster(r), r["market_id"]) for r in sel]
            gc = [(_num(r.get("gap_closed")), _cluster(r), r["market_id"]) for r in sel if _num(r.get("gap_closed")) is not None]
            stat = _value_stat(tw)
            moved = [v for v, _, _ in tw if v != 0]
            stat["n_unchanged"] = len(tw) - len(moved)
            stat["share_toward"] = sum(1 for v in moved if v > 0) / len(moved) if moved else None
            stat["gap_closed"] = _value_stat(gc)["mean"]
            per[cp] = stat
        if per:
            out[g] = per
    return out


def _big_move_stat(sel: list[dict[str, Any]]) -> dict[str, Any] | None:
    sel = [r for r in sel if r.get("big_move") is not None]
    if not sel:
        return None
    return _value_stat([(1.0 if r["big_move"] else 0.0, _cluster(r), r["market_id"]) for r in sel])


def _filtered(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    groups = sorted({r.get("group") for r in rows if _is_filtered(str(r.get("group")))})
    out: dict[str, dict[str, Any]] = {}
    for g in [*groups, BASELINE_GROUP]:
        per: dict[str, Any] = {}
        for cp in FILTERED_CHECKPOINTS:
            st = _big_move_stat([r for r in rows if r.get("group") == g and r["checkpoint"] == cp])
            if st:
                per[cp] = st
        if per:
            out[g] = per
    return out


def _traded(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for cp in CHECKPOINTS:
        sel = [r for r in rows if r["checkpoint"] == cp and _num(r.get("clv")) is not None]
        if sel:
            out[cp] = _value_stat([(_num(r["clv"]), _cluster(r), r["market_id"]) for r in sel])
    return out


def _worth(rows: list[dict[str, Any]], res: dict[str, int]) -> dict[str, Any]:
    """Resolved researched markets with a 7d row: did the move agree with the result, and 7d price vs price then."""
    sel = {}
    for r in rows:
        if (r.get("group") in RESEARCHED_GROUPS and r["checkpoint"] == "7d" and r["market_id"] in res
                and _num(r.get("q0")) is not None and _num(r.get("q_t")) is not None):
            sel[(r["market_id"], r["group"])] = r
    items = list(sel.values())
    out: dict[str, Any] = {"n": len(items), "clusters": len({_cluster(r) for r in items}),
                           "n_dir": 0, "agree": None, "brier_q0": None, "brier_qt": None, "diff": None, "ci": None}
    if not items:
        return out
    ys = [res[r["market_id"]] for r in items]
    q0 = [_num(r["q0"]) for r in items]
    qt = [_num(r["q_t"]) for r in items]
    moved = [(_num(r["move"]), y) for r, y in zip(items, ys) if _num(r.get("move")) not in (None, 0.0)]
    out["n_dir"] = len(moved)
    if moved:
        out["agree"] = sum(1 for m, y in moved if (m > 0) == bool(y)) / len(moved)
    out.update(brier_q0=brier(q0, ys), brier_qt=brier(qt, ys), diff=brier(qt, ys) - brier(q0, ys),
               ci=bootstrap_diff_ci(list(zip(qt, q0, ys)), [_cluster(r) for r in items]))
    return out


def _tables(rows: list[dict[str, Any]], res: dict[str, int]) -> dict[str, Any]:
    clean, noisy = _split_noisy(_latest(rows))
    return {"noisy_markets": noisy, "researched": _researched(clean), "filtered": _filtered(clean),
            "traded": _traded(clean), "worth": _worth(clean, res)}


def price_watch_stats(
    pw_rows: list[dict[str, Any]], resolved: dict[str, int] | None = None, current_era: str | None = None,
) -> dict[str, Any]:
    """``{"n_rows", "current_era", "current": tables | None, "all": tables}``.

    ``current`` keeps only rows whose anchor era is ``current_era``; ``resolved`` is ``{market_id: outcome_yes}``.
    """
    res = resolved or {}
    out: dict[str, Any] = {"n_rows": len(pw_rows), "current_era": current_era, "current": None, "all": None}
    if not pw_rows:
        return out
    out["all"] = _tables(pw_rows, res)
    if current_era is not None:
        cur = [r for r in pw_rows if r.get("era") == current_era]
        if cur:
            out["current"] = _tables(cur, res)
    return out
