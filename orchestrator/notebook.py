"""Overseer notebook: hypotheses tracked across runs, evaluated by a fixed menu of code-computed tests.

Pure functions only (no disk): the vault mixin in ``obsidian_utils/notebook.py`` stores the result.
The Overseer proposes hypotheses (statement + test spec); code computes every number.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from pydantic import ValidationError

from config.trading_constants import OWNER_TEXT_FORBIDDEN_PATTERNS
from obsidian_utils.schemas import EvidencePoint, Hypothesis, Notebook, SliceSpec, TestSpec
from orchestrator.stats import groups as g
from orchestrator.stats.calc import _num, bootstrap_diff_ci, bootstrap_two_sample_diff_ci
from orchestrator.stats.price_watch import (
    FILTERED_CHECKPOINTS, FULL_GROUP, RESEARCHED_GROUPS, _cluster, _is_filtered, _latest, _mean_ci, _split_noisy,
)

NOTEBOOK_MIN_RUNS = 2        # a hypothesis must be tracked in this many runs ...
NOTEBOOK_MIN_CLUSTERS = 8    # ... with at least this many independent events at the latest run
NOTEBOOK_MAX_ACTIVE = 20     # non-dropped hypotheses
STATEMENT_MAX_CHARS = 300
ARM_FALLBACK_MIN_CLUSTERS = 8
DEFAULT_CHECKPOINT = "7d"


# ---- slice matching ---------------------------------------------------------------------------------------------

def _in_q_band(q: float | None, sl: SliceSpec) -> bool:
    if sl.q_low is None and sl.q_high is None:
        return True
    if q is None:
        return False
    if sl.q_low is not None and q < sl.q_low:
        return False
    if sl.q_high is not None and (q > sl.q_high or (q == sl.q_high and sl.q_high < 1.0)):
        return False
    return True


def _field_ok(row: dict[str, Any], sl: SliceSpec, q: float | None) -> bool:
    """Row-level slice fields (everything except scoring group and era)."""
    for f in ("category_group", "confidence_level", "judge_model_arm", "evidence_source", "reason"):
        want = getattr(sl, f)
        if want is not None and row.get(f) != want:
            return False
    return _in_q_band(q, sl)


def _era_ok(sl: SliceSpec, era: str | None, cur: str | None) -> bool:
    return sl.era == "all" or cur is None or era == cur


def _has_no_p(group: str) -> bool:
    """Filtered groups carry only the market price ``q``, never a research estimate ``p``."""
    return group == "triage_reject" or group.startswith("gate_reject:")


def _ledger_items(rows: list[dict[str, Any]], sl: SliceSpec, group: str | None = None, need_p: bool | None = None):
    """Resolved rows of a scoring group (default the slice's, else full research), era-filtered but not
    field-filtered: ``[(row, p | None, q, y, cluster)]``. ``p`` is required except for groups that never have one;
    shadow rows are included only for the ``shadow`` group."""
    res, cur = g.resolutions(rows), g.current_era(rows)
    group = group or sl.scoring_group or FULL_GROUP
    need_p = (not _has_no_p(group)) if need_p is None else need_p
    out = []
    for (m, grp), r in g._latest_by_group(rows, need_p=need_p, include_shadow=group == "shadow").items():
        if grp != group or not _era_ok(sl, g._row_era(r), cur):
            continue
        out.append((r, _num(r.get("p")), g._q_of(r), res[m], g._cluster_of(r)))
    return out


def _sq_q(items) -> tuple[list[float], list[str]]:
    """Per-market squared error of the market price, (q - y)^2, and cluster labels."""
    return [(q - y) ** 2 for _, _, q, y, _ in items], [c for *_, c in items]


def _diffs(items) -> tuple[list[float], list[str]]:
    return [(p - y) ** 2 - (q - y) ** 2 for _, p, q, y, _ in items], [c for *_, c in items]


def _pw_items(rows, pw_rows, sl: SliceSpec, checkpoint: str, need_toward: bool) -> list[dict[str, Any]]:
    """Clean, latest price-watch rows of the slice's group and checkpoint, merged over the market's ledger row."""
    cur = g.current_era(rows)
    ledger_by_m = g._latest_by_market(rows)
    group = sl.scoring_group or FULL_GROUP
    clean, _ = _split_noisy(_latest(pw_rows))
    out = []
    for r in clean:
        if r.get("group") != group or r["checkpoint"] != checkpoint:
            continue
        if need_toward and _num(r.get("toward")) is None:
            continue
        if not need_toward and r.get("big_move") is None:
            continue
        merged = {**ledger_by_m.get(r["market_id"], {}), **r}
        if not _era_ok(sl, r.get("era"), cur):
            continue
        q = _num(r.get("q0"))
        if _field_ok(merged, sl, q if q is not None else g._q_of(merged)):
            out.append(merged)
    return out


# ---- evaluation --------------------------------------------------------------------------------------------------

def _point(n_markets: int, n_clusters: int, effect=None, ci=None, kind: str | None = None, **extra: Any) -> dict[str, Any]:
    return {"n_markets": n_markets, "n_clusters": n_clusters, "effect": effect,
            "ci_low": ci[0] if ci else None, "ci_high": ci[1] if ci else None, "effect_kind": kind, **extra}


def _mean(v: list[float]) -> float:
    return sum(v) / len(v)


def _eval_model_vs_market(rows, sl: SliceSpec) -> dict[str, Any]:
    """Groups with a research estimate: mean Brier(p) - Brier(q) of the slice (negative = we beat the market).

    Filtered groups (no ``p``): mean Brier(q) of the slice minus mean Brier(q) of full-research markets of the same
    era. Positive = the market price was less accurate on what we threw away = possible lost edge."""
    group = sl.scoring_group or FULL_GROUP
    if _has_no_p(group):
        inn = [i for i in _ledger_items(rows, sl) if _field_ok(i[0], sl, i[2])]
        n, k = len(inn), len({i[4] for i in inn})
        full = _ledger_items(rows, sl, group=FULL_GROUP)
        if not inn or not full:
            return _point(n, k, kind="brier_q_vs_full")
        (da, ca), (db, cb) = _sq_q(inn), _sq_q(full)
        return _point(n, k, _mean(da) - _mean(db), bootstrap_two_sample_diff_ci(da, db, ca, cb), "brier_q_vs_full")
    items = [i for i in _ledger_items(rows, sl) if _field_ok(i[0], sl, i[2])]
    if not items:
        return _point(0, 0, kind="brier_p_minus_q")
    d, c = _diffs(items)
    triples = [(p, q, y) for _, p, q, y, _ in items]
    return _point(len(items), len(set(c)), _mean(d), bootstrap_diff_ci(triples, c), "brier_p_minus_q")


def _eval_slice_vs_rest(rows, sl: SliceSpec) -> dict[str, Any]:
    """Slice minus the rest of the same group. With ``p``: difference of (Brier(p) - Brier(q)). Filtered groups:
    difference of Brier(q); positive = the market price was worse inside the slice."""
    group = sl.scoring_group or FULL_GROUP
    no_p = _has_no_p(group)
    pop = _ledger_items(rows, sl)
    inn = [i for i in pop if _field_ok(i[0], sl, i[2])]
    out = [i for i in pop if not _field_ok(i[0], sl, i[2])]
    kind = "brier_q_vs_rest" if no_p else "brier_p_minus_q"
    n, k = len(inn), len({i[4] for i in inn})
    if not inn or not out:
        return _point(n, k, kind=kind)
    (da, ca), (db, cb) = (_sq_q(inn), _sq_q(out)) if no_p else (_diffs(inn), _diffs(out))
    return _point(n, k, _mean(da) - _mean(db), bootstrap_two_sample_diff_ci(da, db, ca, cb), kind)


def _eval_pw_toward(rows, pw_rows, sl: SliceSpec, cp: str) -> dict[str, Any]:
    sel = _pw_items(rows, pw_rows, sl, cp, True)
    if not sel:
        return _point(0, 0, kind="toward")
    vals, cl = [_num(r["toward"]) for r in sel], [_cluster(r) for r in sel]
    mean, ci = _mean_ci(vals, cl)
    return _point(len({r["market_id"] for r in sel}), len(set(cl)), mean, ci, "toward")


def _eval_pw_big_move(rows, pw_rows, sl: SliceSpec, cp: str) -> dict[str, Any]:
    """Big-move share of the slice minus the big-move share of full-research markets (same checkpoint and era).

    Positive = the slice's markets moved a lot more than researched ones do (a filter may be hiding real moves)."""
    kind = "big_move_vs_full"
    sel = _pw_items(rows, pw_rows, sl, cp, False)
    if not sel:
        return _point(0, 0, kind=kind)
    vals, cl = [1.0 if r["big_move"] else 0.0 for r in sel], [_cluster(r) for r in sel]
    n, k, share = len({r["market_id"] for r in sel}), len(set(cl)), _mean(vals)
    base = _pw_items(rows, pw_rows, SliceSpec(scoring_group=FULL_GROUP, era=sl.era), cp, False)
    if not base:
        return _point(n, k, kind=kind, share=share)
    bv, bc = [1.0 if r["big_move"] else 0.0 for r in base], [_cluster(r) for r in base]
    return _point(n, k, share - _mean(bv), bootstrap_two_sample_diff_ci(vals, bv, cl, bc), kind,
                  share=share, baseline_share=_mean(bv))


def _arm_of(row: dict[str, Any], agent: str | None) -> str | None:
    arm = (row.get("agent_arms") or {}).get(agent)
    return arm if arm in ("new", "old") else None


def _eval_arm_compare(rows, pw_rows, sl: SliceSpec, agent: str | None, cp: str) -> dict[str, Any]:
    items = [i for i in _ledger_items(rows, sl) if _field_ok(i[0], sl, i[2]) and _arm_of(i[0], agent)]
    new = [i for i in items if _arm_of(i[0], agent) == "new"]
    old = [i for i in items if _arm_of(i[0], agent) == "old"]
    n, k = len(items), len({i[4] for i in items})
    if k >= ARM_FALLBACK_MIN_CLUSTERS and new and old:
        (da, ca), (db, cb) = _diffs(new), _diffs(old)
        return _point(n, k, _mean(da) - _mean(db), bootstrap_two_sample_diff_ci(da, db, ca, cb), "arm_diff")
    # too few resolved: fall back to the early price-watch signal, same new-minus-old contrast
    sel = _pw_items(rows, pw_rows, sl, cp, True)
    a = [r for r in sel if _arm_of(r, agent) == "new"]
    b = [r for r in sel if _arm_of(r, agent) == "old"]
    nm = len({r["market_id"] for r in a + b})
    kc = len({_cluster(r) for r in a + b})
    if not a or not b:
        return _point(nm, kc, kind="arm_diff")
    va, vb = [_num(r["toward"]) for r in a], [_num(r["toward"]) for r in b]
    ca, cb = [_cluster(r) for r in a], [_cluster(r) for r in b]
    return _point(nm, kc, _mean(va) - _mean(vb), bootstrap_two_sample_diff_ci(va, vb, ca, cb), "arm_diff")


def evaluate(test: TestSpec, rows: list[dict[str, Any]], pw_rows: list[dict[str, Any]],
             run_id: str = "", run_at: str = "") -> EvidencePoint:
    """Run one test of the fixed menu on ledger rows and price-watch rows (pure)."""
    sl, cp = test.slice, test.checkpoint or DEFAULT_CHECKPOINT
    if test.kind == "model_vs_market":
        pt = _eval_model_vs_market(rows, sl)
    elif test.kind == "slice_vs_rest":
        pt = _eval_slice_vs_rest(rows, sl)
    elif test.kind == "pw_toward":
        pt = _eval_pw_toward(rows, pw_rows, sl, cp)
    elif test.kind == "pw_big_move":
        pt = _eval_pw_big_move(rows, pw_rows, sl, cp)
    else:
        pt = _eval_arm_compare(rows, pw_rows, sl, test.agent, cp)
    return EvidencePoint(run_id=run_id, run_at=run_at, **pt)


def update_all(nb: Notebook, rows: list[dict[str, Any]], pw_rows: list[dict[str, Any]],
               run_id: str, now: datetime) -> Notebook:
    """New notebook with one evidence point appended per non-dropped hypothesis."""
    out = nb.model_copy(deep=True)
    run_at = now.isoformat()
    if run_id not in out.runs:
        out.runs.append(run_id)
    for h in out.hypotheses:
        if h.status != "dropped" and not any(pt.run_id == run_id for pt in h.history):  # one point per run
            h.history.append(evaluate(h.test, rows, pw_rows, run_id, run_at))
    return out


def meets_floor(h: Hypothesis) -> bool:
    """Code floor for acting on a hypothesis: seen in enough runs, with enough independent events."""
    return len(h.history) >= NOTEBOOK_MIN_RUNS and h.history[-1].n_clusters >= NOTEBOOK_MIN_CLUSTERS


# ---- Overseer updates --------------------------------------------------------------------------------------------

def _statement_problem(text: Any) -> str | None:
    if not isinstance(text, str) or not text.strip():
        return "empty text"
    if len(text) > STATEMENT_MAX_CHARS:
        return f"text longer than {STATEMENT_MAX_CHARS} chars"
    for reason, pattern in OWNER_TEXT_FORBIDDEN_PATTERNS:
        if re.search(pattern, text, re.IGNORECASE):
            return f"forbidden {reason}"
    return None


def test_problem(test: TestSpec) -> str | None:
    """Why this test can never be scored (so it would give silent zeros), or ``None`` when it can."""
    group = test.slice.scoring_group or FULL_GROUP
    known = group in (FULL_GROUP, "quick_skip", "shadow", "triage_reject") or group.startswith("gate_reject:")
    if not known:
        return f"cannot score unknown scoring group {group!r}"
    if test.kind in ("model_vs_market", "slice_vs_rest"):
        return None
    if test.kind == "pw_toward":
        if group not in RESEARCHED_GROUPS:
            return f"cannot score pw_toward on {group} (no research estimate to move toward)"
    elif test.kind == "pw_big_move":
        if not (_is_filtered(group) or group == FULL_GROUP):
            return f"cannot score pw_big_move on {group} (only filtered groups and full_research)"
        if test.checkpoint and test.checkpoint not in FILTERED_CHECKPOINTS:
            return f"cannot score pw_big_move at checkpoint {test.checkpoint}"
    elif test.kind == "arm_compare":
        if _has_no_p(group) or group == "quick_skip":
            return f"cannot score arm_compare on {group} (agent arms apply to full research)"
    return None


def _next_id(nb: Notebook) -> str:
    nums = [int(m.group(1)) for h in nb.hypotheses if (m := re.fullmatch(r"h(\d+)", h.id))]
    return f"h{max(nums, default=0) + 1}"


def apply_updates(
    nb: Notebook, updates: list[dict[str, Any]], run_id: str,
    rows: list[dict[str, Any]] | None = None, pw_rows: list[dict[str, Any]] | None = None,
    now: datetime | None = None,
) -> tuple[Notebook, list[str]]:
    """Apply Overseer ops ``add`` / ``drop`` / ``note``; bad ops are skipped and returned as reasons.

    When ``rows`` is given, a newly added hypothesis is scored at once (one point for the run that created it, so
    "tracked in 2 runs" means 2 Overseer runs); a run never gets two points for the same hypothesis."""
    out = nb.model_copy(deep=True)
    rejected: list[str] = []
    for i, u in enumerate(updates or []):
        op = u.get("op") if isinstance(u, dict) else None
        tag = f"update {i} ({op})"
        if op == "add":
            bad = _statement_problem(u.get("statement"))
            if bad:
                rejected.append(f"{tag}: statement {bad}")
                continue
            if sum(1 for h in out.hypotheses if h.status != "dropped") >= NOTEBOOK_MAX_ACTIVE:
                rejected.append(f"{tag}: already {NOTEBOOK_MAX_ACTIVE} active hypotheses")
                continue
            try:
                test = TestSpec.model_validate(u.get("test"))
            except ValidationError as exc:
                rejected.append(f"{tag}: invalid test ({exc.errors()[0].get('msg')})")
                continue
            bad = test_problem(test)
            if bad:
                rejected.append(f"{tag}: {bad}")
                continue
            h = Hypothesis(id=_next_id(out), statement=u["statement"].strip(), test=test, created_run=run_id)
            if rows is not None:
                h.history.append(evaluate(test, rows, pw_rows or [], run_id, now.isoformat() if now else ""))
            out.hypotheses.append(h)
        elif op in ("drop", "note"):
            h = next((x for x in out.hypotheses if x.id == u.get("id")), None)
            if h is None:
                rejected.append(f"{tag}: unknown id {u.get('id')!r}")
            elif op == "drop":
                h.status = "dropped"
            else:
                bad = _statement_problem(u.get("text"))
                if bad:
                    rejected.append(f"{tag}: note {bad}")
                else:
                    h.notes.append(u["text"].strip())
        else:
            rejected.append(f"{tag}: unknown op")
    return out, rejected
