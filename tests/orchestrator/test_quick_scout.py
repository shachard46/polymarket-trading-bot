"""QUICK stage ``scout_v1``: scout pull + landscape feed one price-blind quick call; FULL reuses the same-day scout."""

from __future__ import annotations

import json

import pytest

from config.trading_constants import QUICK_STAGE
from orchestrator import ledger
from orchestrator.directives import directive_version, extract_filter_directives
from orchestrator.phases import p3_quick, p3_research
from tests.orchestrator.test_crux_pipeline import ROW, TODAY, Fx, fx  # noqa: F401  (fixture)
from tests.orchestrator.test_phase3_helpers import deep_researcher_complete

Q = 0.4137


def _row():
    return {**ROW, "market_data": {**ROW["market_data"], "yes_price": Q, "no_price": round(1 - Q, 4)}}


def _seed(vault, mid=ROW["market_id"]):
    vault.write_filter_log(mid, {"market_id": mid, "passed": True, "trigger": None,
                                 "confidence_multiplier": 1.0, "details": "ok", "error": None})


def _runner(fx, p, low, high, confidence="medium"):
    def run(role, payload):
        if role == "deep_researcher":
            fx.calls.append((role, json.loads(json.dumps(payload, default=str))))
            return deep_researcher_complete(
                payload, estimated_p=p, p_low=low, p_high=high, confidence=confidence)
        return fx.runner(role, payload)
    return run


def _skips(vault):
    return [r for r in ledger.iter_rows(vault) if r["stage"] == "research_skip"]


def test_skip_with_scout_evidence_and_ledger_fields(vault, fx):  # (a) + (g)
    _seed(vault)
    res = p3_quick._quick_stage(vault, _runner(fx, 0.42, 0.36, 0.48), _row(), vault.read_directives(), TODAY)
    assert res.outcome == "skip"
    (quick,) = fx.of("deep_researcher")
    assert len(quick["research_bundle"]) == 1 and quick["research_bundle"][0]["research_data"].startswith("[E1")
    assert quick["scout"] and quick["mode"] == "quick"
    (skip,) = _skips(vault)
    assert skip["reason"] == "no_divergence"
    assert skip["quick_confidence"] == "medium" and skip["quick_stage"] == QUICK_STAGE
    assert skip["quick_evidence_rows"] == 1 and skip["evidence_source"] != "none"
    state = vault.read_filter_log(ROW["market_id"])["research_state"]
    assert state["quick_stage"] == QUICK_STAGE and state["quick_confidence"] == "medium"


def test_low_confidence_escalates_and_records_fields(vault, fx):  # (b) + (g)
    _seed(vault)
    res = p3_quick._quick_stage(vault, _runner(fx, 0.42, 0.40, 0.44, "low"), _row(), vault.read_directives(), TODAY)
    assert res.outcome == "escalate" and not _skips(vault)
    state = vault.read_filter_log(ROW["market_id"])["research_state"]
    assert state["outcome"] == "escalate" and state["quick_confidence"] == "low"
    assert state["quick_evidence_rows"] == 1 and state["evidence_source"] != "none"


def test_scout_failure_escalates_without_quick_call(vault, fx):  # (c)
    _seed(vault)
    fx.fail.add("scout")
    res = p3_quick._quick_stage(vault, _runner(fx, 0.42, 0.36, 0.48), _row(), vault.read_directives(), TODAY)
    assert res.outcome == "escalate"
    assert not fx.of("deep_researcher")
    state = vault.read_filter_log(ROW["market_id"])["research_state"]
    assert state["outcome"] == "escalate" and "quick_no_evidence" in state["pipeline_flags"]
    assert vault.read_research_bundle_meta(ROW["market_id"]).get("quick_scout") is None  # nothing to reuse


def test_unusable_pull_escalates_without_scout_or_quick_call(vault, fx, monkeypatch):
    _seed(vault)
    monkeypatch.setattr(fx, "fetch", lambda queries: [{"query": q, "research_data": "", "error": "boom"} for q in queries])
    from orchestrator.phases import p3_evidence
    monkeypatch.setattr(p3_evidence, "fetch_research_bundle", fx.fetch)
    res = p3_quick._quick_stage(vault, _runner(fx, 0.42, 0.36, 0.48), _row(), vault.read_directives(), TODAY)
    assert res.outcome == "escalate" and not fx.of("scout") and not fx.of("deep_researcher")


def test_quick_payload_is_price_blind(vault, fx):  # (f)
    _seed(vault)
    p3_quick._quick_stage(vault, _runner(fx, 0.42, 0.36, 0.48), _row(), vault.read_directives(), TODAY)
    for _role, payload in fx.calls:
        text = json.dumps(payload, default=str)
        assert str(Q) not in text and "yes_price" not in text and '"q"' not in text


def test_full_reuses_same_day_quick_scout(vault, fx):  # (d)
    p3_quick._quick_stage(vault, _runner(fx, 0.6, 0.5, 0.7), _row(), vault.read_directives(), TODAY)
    assert len(fx.of("scout")) == 1 and len(fx.queries) == 1
    _, meta, _, _ = p3_research.build_evidence(vault, fx.runner, _row(), TODAY, "lite")
    assert len(fx.of("scout")) == 1  # not re-run
    assert not any("latest news and status" in q for q in fx.queries[1:])  # no second scout pull
    assert fx.of("briefer")[0]["scout"]  # architect got the quick landscape
    assert "scout_failed" not in meta["flags"] and "scout_skipped" not in meta["flags"]

    # the web budget is charged one call for the reused scout, exactly as when scout runs fresh (next day)
    _, fresh_meta, _, _ = p3_research.build_evidence(vault, fx.runner, _row(), "2026-11-20", "lite")
    assert meta["web_calls"] == fresh_meta["web_calls"]


def test_next_day_full_reruns_scout(vault, fx):  # (e)
    p3_quick._quick_stage(vault, _runner(fx, 0.6, 0.5, 0.7), _row(), vault.read_directives(), TODAY)
    p3_research.build_evidence(vault, fx.runner, _row(), "2026-11-20", "lite")
    assert len(fx.of("scout")) == 2
    assert sum("latest news and status" in q for q in fx.queries) == 2


def test_shadow_full_reuses_quick_scout_without_persisting(vault, fx):
    p3_quick._quick_stage(vault, _runner(fx, 0.6, 0.5, 0.7), _row(), vault.read_directives(), TODAY)
    p3_research.build_evidence(vault, fx.runner, _row(), TODAY, "lite", persist=False)
    assert len(fx.of("scout")) == 1


def test_directives_bumped_once_for_quick_stage(tmp_path):  # (h)
    from obsidian_utils import ObsidianManager

    v = ObsidianManager(vault_base=tmp_path)
    v.cold_start_protocol()
    assert f"quick_stage: {QUICK_STAGE}" in v.read_directives() and directive_version(v.read_directives()) == 1

    text = v.read_directives().replace(f"quick_stage: {QUICK_STAGE}\n", "")  # a vault from before scout_v1
    (v._dirs["system"] / "active_directives.md").write_text(text)
    before = extract_filter_directives(text)
    assert v.cold_start_protocol() is False
    after = v.read_directives()
    assert directive_version(after) == 2 and f"quick_stage: {QUICK_STAGE}" in after
    assert extract_filter_directives(after) == before
    assert v.cold_start_protocol() is False and directive_version(v.read_directives()) == 2  # once
