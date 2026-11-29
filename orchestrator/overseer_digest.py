"""Overseer digest and details builders (pure; the vault is only read for post-mortem excerpts).

``build_digest`` gives the Overseer a small, code-computed picture of where our estimates and the market price
differ (ranked candidate patterns, each with a ready-to-adopt test). ``build_details`` answers the investigator's
follow-up requests (per-market lists, post-mortem excerpts, stats sections).
"""

from __future__ import annotations

import copy
import json
import logging
import re
from datetime import datetime
from typing import Any

from pydantic import ValidationError

from obsidian_utils.schemas import Notebook, SliceSpec, TestSpec
from orchestrator import knobs
from orchestrator import notebook as nbk
from orchestrator.stats import groups as g
from orchestrator.stats.calc import _num
from orchestrator.stats.price_watch import FULL_GROUP, _latest, _split_noisy

log = logging.getLogger(__name__)

DIGEST_MAX_BYTES = 12 * 1024
DETAILS_MAX_BYTES = 60 * 1024
MAX_PATTERNS = 15
MIN_PATTERN_CLUSTERS = 5
MAX_NOTEBOOK_POINTS = 3
Q_BANDS = ((0.0, 0.15), (0.15, 0.35), (0.35, 0.65), (0.65, 0.85), (0.85, 1.0))
MAX_DETAIL_SLICES = 5
MAX_DETAIL_SECTIONS = 4
MAX_DETAIL_MARKETS = 25
MAX_DETAIL_POST_MORTEMS = 3
POST_MORTEM_EXCERPT_CHARS = 2048
DETAIL_CHECKPOINT = "7d"


def _size(obj: Any) -> int:
    return len(json.dumps(obj))


# ---- digest ------------------------------------------------------------------------------------------------------

def _label(test: TestSpec, era: str) -> str:
    sl = test.slice
    group = sl.scoring_group or FULL_GROUP
    parts = [group.replace("_", " ")]
    if sl.category_group:
        parts.append(sl.category_group)
    if sl.q_low is not None or sl.q_high is not None:
        parts.append(f"q {sl.q_low if sl.q_low is not None else 0:g}-{sl.q_high if sl.q_high is not None else 1:g}")
    if sl.confidence_level:
        parts.append(f"{sl.confidence_level} confidence")
    if sl.judge_model_arm:
        parts.append(f"judge arm {sl.judge_model_arm}")
    what = {
        "model_vs_market": "our Brier minus market's" if group not in ("triage_reject",)
        and not group.startswith("gate_reject:") else "market Brier here minus full research's",
        "pw_toward": f"price move toward our guess after {test.checkpoint or nbk.DEFAULT_CHECKPOINT}",
        "pw_big_move": f"big-move share minus researched markets' ({test.checkpoint or nbk.DEFAULT_CHECKPOINT})",
    }.get(test.kind, test.kind)
    return f"{', '.join(parts)}: {what}" + (" (all eras)" if era == "all" else "")


def _candidates(rows: list[dict[str, Any]]) -> list[TestSpec]:
    """Candidate tests (current era; the caller also runs each on all eras)."""
    seen: dict[str, set[str]] = {"category_group": set(), "confidence_level": set(), "judge_model_arm": set()}
    for r in rows:
        if g.scoring_group(r) != FULL_GROUP:
            continue
        for f, s in seen.items():
            if r.get(f):
                s.add(str(r[f]))
    out: list[TestSpec] = []

    def add(kind: str, checkpoint: str | None = None, **sl: Any) -> None:
        out.append(TestSpec(kind=kind, slice=SliceSpec(**sl), checkpoint=checkpoint))

    for f in ("category_group", "confidence_level", "judge_model_arm"):
        for v in sorted(seen[f]):
            add("model_vs_market", **{f: v})
    for lo, hi in Q_BANDS:
        add("model_vs_market", q_low=lo, q_high=hi)
    filtered = sorted({g.scoring_group(r) for r in rows
                       if g.scoring_group(r) == "triage_reject" or g.scoring_group(r).startswith("gate_reject:")})
    for grp in filtered:
        add("pw_big_move", "7d", scoring_group=grp)
    for cp in ("3d", "7d"):
        add("pw_toward", cp)
    return out


def _pattern(test: TestSpec, era: str, rows, pw_rows) -> dict[str, Any] | None:
    t = test.model_copy(deep=True)
    t.slice.era = era  # type: ignore[assignment]
    if nbk.test_problem(t) is not None:
        return None
    pt = nbk.evaluate(t, rows, pw_rows)
    if pt.effect is None or pt.ci_low is None or pt.ci_high is None or pt.ci_high - pt.ci_low <= 0:
        return None
    if pt.n_clusters < MIN_PATTERN_CLUSTERS:
        return None
    return {
        "label": _label(t, era), "test": t.model_dump(exclude_none=True),
        "effect": round(pt.effect, 4), "ci_low": round(pt.ci_low, 4), "ci_high": round(pt.ci_high, 4),
        "effect_kind": pt.effect_kind, "n_markets": pt.n_markets, "n_clusters": pt.n_clusters, "era": era,
    }


def _rank(p: dict[str, Any]) -> float:
    return abs(p["effect"]) / (p["ci_high"] - p["ci_low"])


def _coverage(rows, pw_rows) -> dict[str, Any]:
    by_group: dict[str, int] = {}
    for r in g._latest_by_market(rows).values():
        grp = g.scoring_group(r)
        by_group[grp] = by_group.get(grp, 0) + 1
    return {"markets_by_group": dict(sorted(by_group.items())), "resolved": len(g.resolutions(rows)),
            "price_watch_rows": len(pw_rows)}


def _notebook_entries(nb: Notebook) -> list[dict[str, Any]]:
    return [{"id": h.id, "statement": h.statement, "status": h.status, "test": h.test.model_dump(exclude_none=True),
             "last_points": [pt.model_dump(exclude_none=True) for pt in h.history[-MAX_NOTEBOOK_POINTS:]],
             "meets_floor": nbk.meets_floor(h)}
            for h in nb.hypotheses if h.status != "dropped"]


def build_digest(rows: list[dict[str, Any]], pw_rows: list[dict[str, Any]], nb: Notebook, now: datetime) -> dict[str, Any]:
    """Compact digest: coverage, current settings, ranked patterns (each with a ready test), notebook state."""
    patterns: list[dict[str, Any]] = []
    for test in _candidates(rows):
        cur = _pattern(test, "current", rows, pw_rows)
        alle = _pattern(test, "all", rows, pw_rows)
        if cur:
            patterns.append(cur)
        if alle and not (cur and alle["n_markets"] == cur["n_markets"]):
            patterns.append(alle)
    patterns.sort(key=_rank, reverse=True)
    digest: dict[str, Any] = {
        "generated_at": now.isoformat(), "era": g.current_era(rows), "coverage": _coverage(rows, pw_rows),
        "knobs": knobs.snapshot(), "patterns": patterns[:MAX_PATTERNS], "notebook": _notebook_entries(nb),
        "warnings": [],
    }
    if len(patterns) > MAX_PATTERNS:
        digest["warnings"].append(f"{len(patterns) - MAX_PATTERNS} lower-ranked patterns cut (limit {MAX_PATTERNS})")
    cut_patterns = 0
    while _size(digest) > DIGEST_MAX_BYTES and digest["patterns"]:
        digest["patterns"].pop()
        cut_patterns += 1
        digest["warnings"] = [w for w in digest["warnings"] if not w.startswith("size cap: patterns")]
        digest["warnings"].append(f"size cap: patterns cut {cut_patterns} lowest-ranked")
    cut_hist = False
    while _size(digest) > DIGEST_MAX_BYTES and any(len(e["last_points"]) > 1 for e in digest["notebook"]):
        for e in digest["notebook"]:
            if len(e["last_points"]) > 1:
                e["last_points"] = e["last_points"][-1:]
                cut_hist = True
                break
    if cut_hist:
        digest["warnings"].append("size cap: notebook history trimmed to the last point")
    if _size(digest) > DIGEST_MAX_BYTES:
        log.warning("[OVERSEER] digest still %d bytes after trimming (cap %d)", _size(digest), DIGEST_MAX_BYTES)
    if digest["warnings"]:
        log.warning("[OVERSEER] digest trimmed: %s", "; ".join(digest["warnings"]))
    return digest


# ---- details -----------------------------------------------------------------------------------------------------

def _sections(stats_md: str) -> dict[str, str]:
    heads = list(re.finditer(r"^## (.+)$", stats_md, flags=re.M))
    out: dict[str, str] = {}
    for i, m in enumerate(heads):
        end = heads[i + 1].start() if i + 1 < len(heads) else len(stats_md)
        out[m.group(1).strip()] = stats_md[m.start():end].strip()
    return out


def _titles(vault: Any) -> dict[str, str]:
    """market_id -> question, from concierge offer files (the only persisted copy of a market title)."""
    root = (getattr(vault, "_dirs", None) or {}).get("concierge")
    out: dict[str, str] = {}
    for path in sorted(root.rglob("offer-*.json")) if root is not None else []:
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
            if d.get("market_id") and d.get("question"):
                out[str(d["market_id"])] = str(d["question"])
        except (OSError, ValueError, AttributeError):
            continue
    return out


def _slice_detail(req: dict[str, Any], rows, pw_rows, pm_paths: dict[str, Any],
                  failure: dict[str, str], toward: dict[str, float],
                  titles: dict[str, str]) -> dict[str, Any]:
    sl = SliceSpec.model_validate(req.get("slice") or {})
    items = [i for i in nbk._ledger_items(rows, sl) if nbk._field_ok(i[0], sl, i[2])]
    items.sort(key=lambda i: str(i[0].get("ts")), reverse=True)
    markets = []
    for r, p, q, y, _c in items[:MAX_DETAIL_MARKETS]:
        m = r["market_id"]
        markets.append({"market_id": m, "title": r.get("market_title") or r.get("title") or r.get("question") or titles.get(m) or m,
                        "category_group": r.get("category_group"), "p": p, "q": q, "outcome": y,
                        "toward_7d": toward.get(m), "failure_class": failure.get(m)})
    pms = []
    for mk in markets:
        path = pm_paths.get(mk["market_id"])
        if path is not None and len(pms) < MAX_DETAIL_POST_MORTEMS:
            pms.append({"market_id": mk["market_id"],
                        "excerpt": path.read_text(encoding="utf-8")[:POST_MORTEM_EXCERPT_CHARS]})
    return {"slice": sl.model_dump(exclude_none=True), "why": req.get("why"), "n_markets": len(items),
            "markets": markets, "post_mortems": pms}


def build_details(requests: list[dict[str, Any]], rows: list[dict[str, Any]], pw_rows: list[dict[str, Any]],
                  vault: Any, stats_md: str) -> dict[str, Any]:
    """Follow-up data for the Overseer. A request with a ``slice`` asks for that slice's markets (<= 5);
    a request with a ``section`` names a ``stats.md`` ``## `` heading (<= 4). Size capped at DETAILS_MAX_BYTES."""
    warnings: list[str] = []
    slice_reqs = [r for r in requests if isinstance(r, dict) and "slice" in r]
    sect_reqs = [r.get("section") for r in requests if isinstance(r, dict) and "section" in r]
    if len(slice_reqs) > MAX_DETAIL_SLICES:
        warnings.append(f"{len(slice_reqs) - MAX_DETAIL_SLICES} slice requests ignored (limit {MAX_DETAIL_SLICES})")
    if len(sect_reqs) > MAX_DETAIL_SECTIONS:
        warnings.append(f"{len(sect_reqs) - MAX_DETAIL_SECTIONS} section requests ignored (limit {MAX_DETAIL_SECTIONS})")

    pm_paths = {p.stem: p for p in vault.iter_post_mortems()}
    failure = {r["market_id"]: str(r.get("failure_class"))
               for r in rows if r.get("stage") == "post_mortem" and r.get("failure_class")}
    clean, _ = _split_noisy(_latest(pw_rows))
    toward = {r["market_id"]: _num(r["toward"]) for r in clean
              if r.get("checkpoint") == DETAIL_CHECKPOINT and r.get("group") == FULL_GROUP and _num(r.get("toward")) is not None}

    titles = _titles(vault)
    slices = []
    for req in slice_reqs[:MAX_DETAIL_SLICES]:
        try:
            slices.append(_slice_detail(req, rows, pw_rows, pm_paths, failure, toward, titles))
        except (ValidationError, TypeError) as exc:
            warnings.append(f"slice request skipped (invalid): {str(exc).splitlines()[0][:100]}")
    avail = _sections(stats_md)
    sections: dict[str, str] = {}
    for name in sect_reqs[:MAX_DETAIL_SECTIONS]:
        if name in avail:
            sections[name] = avail[name]
        else:
            warnings.append(f"stats section {name!r} not found, ignored")

    out: dict[str, Any] = {"slices": slices, "stats_sections": sections, "warnings": warnings}
    cuts: list[str] = []

    def over() -> bool:
        return _size(out) + 160 > DETAILS_MAX_BYTES  # room for the cut notice

    for name in reversed(list(sections)):
        if over():
            del sections[name]
            cuts.append(f"stats section {name}")
    for s in reversed(slices):
        while over() and s["post_mortems"]:
            s["post_mortems"].pop()
            cuts.append(f"post-mortem excerpt of slice {s['slice']}")
    for s in reversed(slices):
        while over() and s["markets"]:
            s["markets"].pop()
            cuts.append(f"market row of slice {s['slice']}")
    if cuts:
        summary = f"size cap {DETAILS_MAX_BYTES} bytes: cut {len(cuts)} item(s), first: {cuts[0]}"
        warnings.append(summary)
        log.warning("[OVERSEER] details cut to fit: %s", summary)
        while over() and warnings[:-1]:  # last resort: drop other notes, keep the cut notice
            warnings.pop(0)
    return out
