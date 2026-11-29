"""Ledger-row groupings: resolutions, latest-decision-per-market, Brier by group."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Iterable

from config.pipeline_eras import era_for_ts
from config.trading_constants import CONFIDENCE_WIDTH_BUCKETS, JUDGE_SCORE_LEVELS
from orchestrator import ledger
from orchestrator.stats.calc import _brier_group, bootstrap_diff_ci, _brier_or_none, _num, brier

MIN_FIT_N = 50
_SKIP_STAGES = ("gate_reject", "triage_reject", "research_skip")
OFFER_FINAL_STAGES = ("offer_declined", "offer_expired", "offer_stale")
_COUNTERFACTUAL_STAGES = ("below_edge", "research_skip") + OFFER_FINAL_STAGES
SHADOW_STAGE = "shadow_research"  # measure-only rows; never part of the main Brier / P&L
TRIAGE_SHADOW_STAGE = "triage_shadow"
COVERAGE_STAGE = "signal_coverage"
# Measure-only / bookkeeping stages: never part of the main Brier, P&L or lambda paths.
_NON_DECISION = (
    ledger.RESOLUTION_STAGE, ledger.POST_MORTEM_STAGE, SHADOW_STAGE,
    TRIAGE_SHADOW_STAGE, "shadow_failed", COVERAGE_STAGE,
    "offer_pending", "offer_approved", "user_vote",
)
_COVERAGE_SIGNALS = (
    "volume_24h", "day_price_change", "bid_ask", "holders", "price_history", "trades", "book",
)
_INTEG_REASONS = ("ramp_thin", "wallet_dominated", "rules_changed", "disputed_before")
_GATE_FLAG_REASONS = ("suspicious_move", "concentrated", "wide_spread")


def resolutions(rows: Iterable[dict[str, Any]]) -> dict[str, int]:
    return {
        r["market_id"]: int(r["outcome_yes"])
        for r in rows
        if r.get("stage") == ledger.RESOLUTION_STAGE and r.get("outcome_yes") in (0, 1)
    }


def _latest_by_market(rows: Iterable[dict[str, Any]], stages: Iterable[str] | None = None):
    wanted = set(stages) if stages is not None else None
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        st = r.get("stage")
        if st in _NON_DECISION or not r.get("market_id") or r.get("market_id") == "_tick":
            continue
        if wanted is None or st in wanted:
            out[r["market_id"]] = r
    return out


# ---- scoring groups: what a row's p and q mean depends on which pipeline arm wrote it --------------------------

FULL_GROUP = "full_research"
_BOOKKEEPING = (
    ledger.RESOLUTION_STAGE, ledger.POST_MORTEM_STAGE, "shadow_failed", COVERAGE_STAGE,
    "offer_pending", "offer_approved", "user_vote",
)
_SHADOW_STAGES = (SHADOW_STAGE, TRIAGE_SHADOW_STAGE, "shadow_failed")


def scoring_group(row: dict[str, Any]) -> str:
    """Analysis group of a ledger row, derived from ``stage``/``reason`` (so old rows need no backfill).

    ``gate_reject:<reason>`` | ``triage_reject`` | ``quick_skip`` (research_skip no_divergence) |
    ``full_research`` (other research_skip, below_edge, traded, offer_*) | ``shadow`` | ``system``.
    """
    stage, reason = row.get("stage"), row.get("reason")
    if stage == "gate_reject":
        return f"gate_reject:{reason or 'unknown'}"
    if stage == "triage_reject":
        return "triage_reject"
    if stage == "research_skip":
        return "quick_skip" if reason == "no_divergence" else FULL_GROUP
    if stage in ("below_edge", "traded") or str(stage).startswith("offer_"):
        return FULL_GROUP
    if stage in _SHADOW_STAGES:
        return "shadow"
    return "system"


def _row_time(row: dict[str, Any]) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(row.get("ts")))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _row_era(row: dict[str, Any]) -> str:
    try:
        return era_for_ts(row.get("ts"))
    except (TypeError, ValueError):
        return "unknown"


def _q_of(row: dict[str, Any]) -> float | None:
    """The market price to score against: ``q_research`` (q when the research was done) when present, else ``q``."""
    q = _num(row.get("q_research"))
    return q if q is not None else _num(row.get("q"))


def _cluster_of(row: dict[str, Any]) -> str:
    return str(row.get("event_id") or row.get("market_id"))


_EPOCH = datetime.min.replace(tzinfo=timezone.utc)


def _latest_by_group(
    rows: list[dict[str, Any]], need_p: bool = True, include_shadow: bool = False,
) -> dict[tuple[str, str], dict[str, Any]]:
    """``{(market, scoring group): row}`` for resolved markets: the latest row BY ``ts`` (file order breaks ties)
    that has q (and p when ``need_p``) and was written before the market's resolution."""
    res = resolutions(rows)
    res_ts: dict[str, datetime] = {}
    for r in rows:
        if r.get("stage") == ledger.RESOLUTION_STAGE and r.get("market_id") in res:
            t = _row_time(r)
            if t is not None and (r["market_id"] not in res_ts or t < res_ts[r["market_id"]]):
                res_ts[r["market_id"]] = t
    best: dict[tuple[str, str], tuple[tuple[datetime, int], dict[str, Any]]] = {}
    for i, r in enumerate(rows):
        st, m = r.get("stage"), r.get("market_id")
        if st in _BOOKKEEPING or m not in res or m == "_tick":
            continue
        if st in _NON_DECISION and not (include_shadow and st in (SHADOW_STAGE, TRIAGE_SHADOW_STAGE)):
            continue
        t = _row_time(r)
        if t is not None and m in res_ts and t > res_ts[m]:
            continue
        if _q_of(r) is None or (need_p and _num(r.get("p")) is None):
            continue
        key, rank = (m, scoring_group(r)), (t or _EPOCH, i)
        if key not in best or rank >= best[key][0]:
            best[key] = (rank, r)
    return {k: v[1] for k, v in best.items()}


def _latest_scored(rows: list[dict[str, Any]], group: str = FULL_GROUP) -> dict[str, dict[str, Any]]:
    """``{market: row}`` of one scoring group's latest scored row per resolved market (default full research)."""
    return {m: r for (m, g), r in _latest_by_group(rows).items() if g == group}


def scored_triples(rows: list[dict[str, Any]]) -> list[tuple[float, float, int]]:
    """``(p, q, outcome)`` per resolved full-research market (q = ``q_research`` when present)."""
    return [(t[0], t[1], t[2]) for t in scored_items(rows)]


def scored_items(rows: list[dict[str, Any]]) -> list[tuple[float, float, int, str, str]]:
    """``(p, q, outcome, cluster, era)`` per resolved full-research market."""
    res = resolutions(rows)
    return [(_num(r["p"]), _q_of(r), res[m], _cluster_of(r), _row_era(r)) for m, r in _latest_scored(rows).items()]


def current_era(rows: list[dict[str, Any]]) -> str | None:
    """Era of the newest full-research row (by ts), resolved or not; ``None`` when there is none."""
    best: tuple[datetime, int] | None = None
    era = None
    for i, r in enumerate(rows):
        if r.get("stage") in _BOOKKEEPING or not r.get("market_id") or scoring_group(r) != FULL_GROUP:
            continue
        rank = (_row_time(r) or _EPOCH, i)
        if best is None or rank >= best:
            best, era = rank, _row_era(r)
    return era


def _group_stat(items: list[tuple[float | None, float, int, str]]) -> dict[str, Any]:
    """Stats of ``(p or None, q, outcome, cluster)`` items: n, clusters, Brier(q), and p-vs-q over those with p."""
    out: dict[str, Any] = {
        "n": len(items), "clusters": len({c for *_, c in items}),
        "brier_q": brier([q for _, q, _, _ in items], [y for _, _, y, _ in items]) if items else None,
        "n_p": 0, "brier_p": None, "brier_q_p": None, "diff": None, "ci": None,
    }
    withp = [(p, q, y, c) for p, q, y, c in items if p is not None]
    if withp:
        ys = [y for _, _, y, _ in withp]
        bp = brier([p for p, _, _, _ in withp], ys)
        bq = brier([q for _, q, _, _ in withp], ys)
        out.update(
            n_p=len(withp), brier_p=bp, brier_q_p=bq, diff=bp - bq,
            ci=bootstrap_diff_ci([(p, q, y) for p, q, y, _ in withp], [c for *_, c in withp]),
        )
    return out


def _group_order(g: str) -> tuple[int, str]:
    order = {FULL_GROUP: 0, "quick_skip": 1, "triage_reject": 2}
    return (order.get(g, 3 if g.startswith("gate_reject:") else 4), g)


def model_vs_market(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Per scoring group: n markets, n clusters, Brier(p), Brier(q) and the diff with a cluster CI.

    ``{"current_era": name | None, "current": {group: stat}, "all": {group: stat}}``; ``current`` keeps only rows
    written in the era of the newest full-research row. One market counts once per group (its latest row by ts).
    """
    res = resolutions(rows)
    cur = current_era(rows)
    by_group: dict[str, list[tuple[float | None, float, int, str, str]]] = defaultdict(list)
    for (m, g), r in _latest_by_group(rows, need_p=False, include_shadow=True).items():
        by_group[g].append((_num(r.get("p")), _q_of(r), res[m], _cluster_of(r), _row_era(r)))
    out: dict[str, Any] = {"current_era": cur, "current": {}, "all": {}}
    for g in sorted(by_group, key=_group_order):
        items = by_group[g]
        out["all"][g] = _group_stat([i[:4] for i in items])
        sel = [i[:4] for i in items if i[4] == cur]
        if cur is not None and sel:
            out["current"][g] = _group_stat(sel)
    return out


def diffs_by_directive_version(rows: list[dict[str, Any]]) -> dict[int, tuple[list[float], list[str]]]:
    """``{directive_version: (per-market (p-y)^2 - (q-y)^2, cluster labels)}`` over resolved full-research markets."""
    res = resolutions(rows)
    out: dict[int, tuple[list[float], list[str]]] = defaultdict(lambda: ([], []))
    for m, r in _latest_scored(rows).items():
        try:
            version = int(r.get("directive_version") or 0)
        except (TypeError, ValueError):
            continue
        p, q, y = _num(r["p"]), _q_of(r), res[m]
        out[version][0].append((p - y) ** 2 - (q - y) ** 2)
        out[version][1].append(_cluster_of(r))
    return dict(out)


def market_groups(rows: list[dict[str, Any]]) -> dict[str, str]:
    """``{resolved market: scoring group}`` of its latest decision row (shadow rows only if it has no other)."""
    res = resolutions(rows)
    decision: dict[str, str] = {}
    shadow: dict[str, str] = {}
    for r in rows:
        st, m = r.get("stage"), r.get("market_id")
        if m not in res or st in _BOOKKEEPING and st not in _SHADOW_STAGES or m == "_tick":
            continue
        (shadow if st in _NON_DECISION else decision)[m] = scoring_group(r)
    return {m: decision.get(m) or shadow.get(m) or "system" for m in res}


def resolved_markets_in_order(rows: list[dict[str, Any]]) -> list[str]:
    """Resolved market ids in order of their first resolution row (the ledger is append-only)."""
    seen: dict[str, None] = {}
    for r in rows:
        if r.get("stage") == ledger.RESOLUTION_STAGE and r.get("outcome_yes") in (0, 1) and r.get("market_id"):
            seen.setdefault(r["market_id"], None)
    return list(seen)


def brier_by_directive_version(rows: list[dict[str, Any]]) -> dict[int, tuple[int, float]]:
    """``{directive_version: (n_scored, model Brier)}`` over resolved full-research markets.

    A market is attributed to the ``directive_version`` stamped on its latest full-research row that
    carries both ``p`` and ``q`` (the version that produced the estimate).
    """
    res = resolutions(rows)
    groups: dict[int, list[tuple[float, int]]] = defaultdict(list)
    for m, r in _latest_scored(rows).items():
        try:
            version = int(r.get("directive_version") or 0)
        except (TypeError, ValueError):
            continue
        groups[version].append((_num(r["p"]), res[m]))
    return {
        v: (len(pairs), brier([p for p, _ in pairs], [y for _, y in pairs]))
        for v, pairs in groups.items()
    }


def _brier_by_key(rows: list[dict[str, Any]], key) -> dict[str, tuple[int, float, float]]:
    """``{key(row): (n, brier_p, brier_p - brier_q)}`` over resolved full-research scored markets."""
    res = resolutions(rows)
    groups: dict[str, list[tuple[float, float, int]]] = defaultdict(list)
    for m, r in _latest_scored(rows).items():
        groups[str(key(r))].append((_num(r["p"]), _q_of(r), res[m]))
    out = {}
    for k, t in sorted(groups.items()):
        ys = [y for _, _, y in t]
        bp = brier([p for p, _, _ in t], ys)
        out[k] = (len(t), bp, bp - brier([q for _, q, _ in t], ys))
    return out


def _brier_by_field(rows: list[dict[str, Any]], field: str) -> dict[str, tuple[int, float, float]]:
    """``{value of field: (n, brier_p, brier_p - brier_q)}`` over resolved scored markets (absent: ``unknown``)."""
    return _brier_by_key(rows, lambda r: r.get(field) or "unknown")


def brier_by_era(rows: list[dict[str, Any]]) -> dict[str, tuple[int, float, float]]:
    """``{pipeline era: (n, brier_p, brier_p - brier_q)}`` over resolved full-research markets."""
    return _brier_by_key(rows, _row_era)


def brier_by_category_group(rows: list[dict[str, Any]]) -> dict[str, tuple[int, float, float]]:
    """``{category_group: (n, brier_p, brier_p - brier_q)}`` over resolved full-research markets."""
    from orchestrator.categories import normalize_category

    # rows written before stage 1 carry only the raw `category` (often none): derive the group, else unknown
    return _brier_by_key(
        rows, lambda r: r.get("category_group") or (normalize_category(r["category"]) if r.get("category") else "unknown")
    )


def brier_by_evidence_source(rows: list[dict[str, Any]]) -> dict[str, tuple[int, float, float]]:
    """``{evidence_source: (n, brier_p, brier_p - brier_q)}`` over resolved scored markets."""
    return _brier_by_field(rows, "evidence_source")


def brier_by_judge_arm(rows: list[dict[str, Any]]) -> dict[str, tuple[int, float, float]]:
    """``{judge_arm: (n, brier_p, brier_p - brier_q)}`` over resolved scored markets (``one`` vs ``two`` judges)."""
    return _brier_by_field(rows, "judge_arm")


def brier_by_judge_model_arm(rows: list[dict[str, Any]]) -> dict[str, tuple[int, float, float]]:
    """``{judge_model_arm: (n, brier_p, brier_p - brier_q)}`` over resolved scored markets (``deepseek`` vs ``primary``)."""
    return _brier_by_field(rows, "judge_model_arm")


def researched_by_judge_model_arm(rows: list[dict[str, Any]]) -> dict[str, tuple[int, int]]:
    """``{judge_model_arm: (n researched markets, n that fell back to the primary model)}`` from each market's latest row."""
    out: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for r in _latest_by_market(rows, None).values():
        arm = r.get("judge_model_arm")
        if arm and r.get("pipeline"):  # FULL-stage rows only (quick rows carry the arm but no pipeline)
            out[str(arm)][0] += 1
            out[str(arm)][1] += "judge_model_fallback" in (r.get("pipeline_flags") or [])
    return {k: (v[0], v[1]) for k, v in sorted(out.items())}


def brier_by_prior_kind(rows: list[dict[str, Any]]) -> dict[str, tuple[int, float, float]]:
    """``{prior_kind: (n, brier_p, brier_p - brier_q)}`` over resolved scored markets (absent: ``unknown``)."""
    return _brier_by_field(rows, "prior_kind")


def researched_by_prior_kind(rows: list[dict[str, Any]]) -> dict[str, int]:
    """``{prior_kind: n researched markets}``: distinct markets whose latest decision-type row carries a prior kind."""
    out: dict[str, int] = defaultdict(int)
    for r in _latest_by_market(rows, None).values():
        if r.get("prior_kind"):
            out[str(r["prior_kind"])] += 1
    return dict(out)


# ---- confidence signals (conf_v1): code level vs judge score vs range width -------------------------------------

CONFIDENCE_SIGNALS = ("code level", "judge score", "range width")


def _score_bucket(r: dict[str, Any]) -> str:
    s = _num(r.get("judge_confidence_score"))
    if s is None:
        return "unknown"
    his = [10] + [lo - 1 for lo, _ in JUDGE_SCORE_LEVELS[:-1]]  # (8,4,1) -> upper ends 10, 7, 3
    for (lo, _), hi in zip(JUDGE_SCORE_LEVELS, his):
        if s >= lo:
            return f"{lo}-{hi}"
    return "unknown"


def _width_bucket(r: dict[str, Any]) -> str:
    lo, hi = _num(r.get("p_low")), _num(r.get("p_high"))
    if lo is None or hi is None:
        return "unknown"
    w = hi - lo
    a, b = CONFIDENCE_WIDTH_BUCKETS
    return f"<{a:.2f}" if w < a else (f"{a:.2f}-{b:.2f}" if w <= b else f">{b:.2f}")


_SIGNAL_KEYS = {
    "code level": lambda r: str(r.get("confidence_level") or "unknown"),
    "judge score": _score_bucket,
    "range width": _width_bucket,
}
_SIGNAL_ORDER = {
    "code level": ("high", "medium", "low", "unknown"),
    "judge score": ("1-3", "4-7", "8-10", "unknown"),
    "range width": ("<0.20", "0.20-0.35", ">0.35", "unknown"),
}


def confidence_signal_stats(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Per signal bucket over ALL researched markets (latest decision row with a p, traded or not).

    Each entry: signal, bucket, researched (n), resolved (n scored), brier (of p), mean_abs (mean |p - outcome|), lam
    (fit_lambda over the bucket's triples, None below MIN_FIT_N). Empty buckets are dropped (unknown only when used).
    """
    res = resolutions(rows)
    latest = {m: r for m, r in _latest_by_market(rows, None).items() if _num(r.get("p")) is not None}
    scored = _latest_scored(rows)
    out: list[dict[str, Any]] = []
    for signal, key in _SIGNAL_KEYS.items():
        researched: dict[str, int] = defaultdict(int)
        for r in latest.values():
            researched[key(r)] += 1
        triples: dict[str, list[tuple[float, float, int]]] = defaultdict(list)
        for m, r in scored.items():
            triples[key(r)].append((_num(r["p"]), _q_of(r), res[m]))
        for bucket in _SIGNAL_ORDER[signal]:
            n_res, t = researched.get(bucket, 0), triples.get(bucket, [])
            if not n_res and not t:
                continue
            ys = [y for _, _, y in t]
            ps = [p for p, _, _ in t]
            out.append({
                "signal": signal, "bucket": bucket, "researched": n_res, "resolved": len(t),
                "brier": brier(ps, ys) if t else None,
                "mean_abs": sum(abs(p - y) for p, y in zip(ps, ys)) / len(t) if t else None,
                "lam": _fit_lambda_triples(t),
            })
    return out


def brier_by_runner_backend(rows: list[dict[str, Any]]) -> dict[str, tuple[int, float, float]]:
    """``{runner_backend: (n, brier_p, brier_p - brier_q)}`` over resolved scored markets."""
    return _brier_by_field(rows, "runner_backend")


def brier_by_model(rows: list[dict[str, Any]]) -> dict[str, tuple[int, float, float]]:
    """``{model: (n, brier_p, brier_p - brier_q)}`` over resolved scored markets (absent: ``unknown``)."""
    return _brier_by_field(rows, "model")


def brier_by_provider(rows: list[dict[str, Any]]) -> dict[str, tuple[int, float, float]]:
    """``{provider: (n, brier_p, brier_p - brier_q)}`` over resolved scored markets (absent: ``unknown``)."""
    return _brier_by_field(rows, "provider")


def brier_shadow(
    rows: list[dict[str, Any]],
) -> tuple[int, float | None, float | None, float | None]:
    """``(n, Brier(quick p), Brier(full p), Brier(q))`` over resolved shadow markets.

    Uses each market's latest ``shadow_research`` row having quick_p, p and q (Brier is ``None`` if n = 0).
    """
    res = resolutions(rows)
    latest: dict[str, dict[str, Any]] = {}
    for r in rows:
        if r.get("stage") == SHADOW_STAGE and r.get("market_id") in res:
            if all(_num(r.get(k)) is not None for k in ("quick_p", "p", "q")):
                latest[r["market_id"]] = r
    if not latest:
        return 0, None, None, None
    ys = [res[m] for m in latest]
    cols = [[_num(r[k]) for r in latest.values()] for k in ("quick_p", "p", "q")]
    return (len(ys), *(brier(c, ys) for c in cols))


def triage_shadow_stats(rows: list[dict[str, Any]]) -> dict[str, tuple[int, float | None, float | None]]:
    """`{kind: (n, Brier(quick p), Brier(q))}` over resolved triage_shadow markets (no error row).

    kinds: `not_researchable`, `manipulation_risk`, `all`. Latest triage_shadow row per market.
    """
    res = resolutions(rows)
    latest: dict[str, dict[str, Any]] = {}
    for r in rows:
        if r.get("stage") == TRIAGE_SHADOW_STAGE and r.get("market_id") in res and not r.get("error"):
            if _num(r.get("p")) is not None and _num(r.get("q")) is not None:
                latest[r["market_id"]] = r
    out = {}
    for kind in ("not_researchable", "manipulation_risk", "all"):
        sel = [(m, r) for m, r in latest.items() if kind == "all" or r.get("triage_kind") == kind
               or (r.get("triage_kind") is None and (r.get("reason") == "manipulation_risk") == (kind == "manipulation_risk"))]
        n, bp = _brier_group([(_num(r["p"]), res[m]) for m, r in sel])
        out[kind] = (n, bp, _brier_group([(_num(r["q"]), res[m]) for m, r in sel])[1])
    return out


def signal_coverage_stats(rows: list[dict[str, Any]], now: datetime | None = None) -> dict[str, Any]:
    """Latest-tick and 7-day `(missing, total)` per signal from `signal_coverage` rows."""
    now = now or datetime.now(tz=timezone.utc)
    cov = [r for r in rows if r.get("stage") == COVERAGE_STAGE]
    latest = cov[-1] if cov else None
    out: dict[str, Any] = {"ticks": len(cov), "signals": {}}
    for sig in _COVERAGE_SIGNALS:
        lm = lt = wm = wt = 0
        if latest and isinstance(latest.get(sig), dict):
            lm, lt = int(latest[sig].get("missing") or 0), int(latest[sig].get("total") or 0)
        for r in cov:
            try:
                age = (now - datetime.fromisoformat(str(r.get("ts")))).total_seconds()
            except (TypeError, ValueError):
                continue
            if age <= 7 * 86400 and isinstance(r.get(sig), dict):
                wm += int(r[sig].get("missing") or 0)
                wt += int(r[sig].get("total") or 0)
        out["signals"][sig] = {"latest": (lm, lt), "week": (wm, wt)}
    return out


def gate_flag_stats(rows: list[dict[str, Any]]) -> dict[str, tuple[int, float | None]]:
    """`{group: (n, Brier(q))}` on resolved markets: gate_reject by flag reason vs markets that passed the gate.

    Uses each market's latest `gate_reject` row (reasons suspicious_move/concentrated/wide_spread);
    'passed_gate' = resolved markets with any non-gate_reject decision row (reached triage or beyond).
    Holder-based flags are further split by `holder_basis` when present (e.g. `concentrated/supply`).
    """
    res = resolutions(rows)
    groups: dict[str, dict[str, float]] = defaultdict(dict)
    rejected: dict[str, dict[str, Any]] = {}
    passed: dict[str, float] = {}
    for r in rows:
        st, m = r.get("stage"), r.get("market_id")
        if st in _NON_DECISION or not m or m == "_tick" or m not in res or _num(r.get("q")) is None:
            continue
        if st == "gate_reject":
            if r.get("reason") in _GATE_FLAG_REASONS:
                rejected[m] = r
            else:
                rejected.pop(m, None)
        elif st in ("triage_reject", "research_skip", "below_edge", "traded"):
            passed[m] = _num(r["q"])
    for m, r in rejected.items():
        if m in passed:
            continue
        key = r["reason"] + (f"/{r['holder_basis']}" if r.get("holder_basis") and r["reason"] == "concentrated" else "")
        groups[key][m] = _num(r["q"])
        groups[r["reason"]][m] = _num(r["q"])
    groups["passed_gate"] = passed
    return {key: _brier_group([(q, res[m]) for m, q in d.items()]) for key, d in sorted(groups.items())}


def market_integrity_stats(rows: list[dict[str, Any]]) -> dict[str, dict[str, tuple[int, float | None]]]:
    """Brier(q) on resolved markets by integ_score band, and by the integrity gate-reject reasons.

    ``bands``: latest decision row's ``integ_score`` (>=0.8, 0.5-0.8, <0.5, unknown).
    ``rejects``: latest ``gate_reject`` per market with one of the integrity reasons.
    Each value is ``(n, Brier(q))``; q is the market's latest decision-row q.
    """
    res = resolutions(rows)
    q_by: dict[str, float] = {}
    score_by: dict[str, float | None] = {}
    rej_by: dict[str, str] = {}
    for r in rows:
        st, m = r.get("stage"), r.get("market_id")
        if st in _NON_DECISION or not m or m == "_tick" or m not in res:
            continue
        q = _num(r.get("q"))
        if q is not None:
            q_by[m] = q
        sc = _num(r.get("integ_score"))
        if sc is not None:
            score_by[m] = sc
        if st == "gate_reject":
            if r.get("reason") in _INTEG_REASONS:
                rej_by[m] = r["reason"]
            else:
                rej_by.pop(m, None)
    bands: dict[str, list[str]] = {">=0.8": [], "0.5-0.8": [], "<0.5": [], "unknown": []}
    for m in q_by:
        sc = score_by.get(m)
        key = "unknown" if sc is None else ">=0.8" if sc >= 0.8 else "0.5-0.8" if sc >= 0.5 else "<0.5"
        bands[key].append(m)
    rejects: dict[str, list[str]] = {k: [] for k in _INTEG_REASONS}
    for m, reason in rej_by.items():
        if m in q_by:
            rejects[reason].append(m)

    def score_group(groups: dict[str, list[str]]) -> dict[str, tuple[int, float | None]]:
        return {k: _brier_group([(q_by[m], res[m]) for m in ids]) for k, ids in groups.items()}

    return {"bands": score_group(bands), "rejects": score_group(rejects)}


def failure_class_counts(rows: list[dict[str, Any]]) -> dict[str, int]:
    """Count of the latest ``post_mortem`` row's ``failure_class`` per market."""
    latest: dict[str, str] = {}
    for r in rows:
        if r.get("stage") == ledger.POST_MORTEM_STAGE and r.get("market_id"):
            latest[r["market_id"]] = str(r.get("failure_class") or "unclassified")
    counts: dict[str, int] = defaultdict(int)
    for fc in latest.values():
        counts[fc] += 1
    return dict(sorted(counts.items()))


def fit_lambda(rows: list[dict[str, Any]]) -> float | None:
    """λ in [0,1] minimising Brier of q + λ(p - q) over resolved rows; ``None`` if n < 50."""
    return _fit_lambda_triples(scored_triples(rows))


def _fit_lambda_triples(triples: list[tuple[float, float, int]]) -> float | None:
    """The λ fit over (p, q, outcome) triples; ``None`` if n < MIN_FIT_N."""
    if len(triples) < MIN_FIT_N:
        return None
    best, best_loss = 0.0, float("inf")
    for i in range(101):
        lam = i / 100
        loss = sum((q + lam * (p - q) - y) ** 2 for p, q, y in triples)
        if loss < best_loss - 1e-12:
            best, best_loss = lam, loss
    return best


def false_negative_rate(rows: list[dict[str, Any]]) -> tuple[int, float | None]:
    """Proxy: share of rejected/skipped resolved markets where |outcome - q| > 0.5."""
    res = resolutions(rows)
    hits = n = 0
    for m, r in _latest_by_market(rows, _SKIP_STAGES).items():
        q = _num(r.get("q"))
        if m in res and q is not None:
            n += 1
            hits += abs(res[m] - q) > 0.5
    return n, (hits / n if n else None)
