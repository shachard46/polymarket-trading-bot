"""Stage 1 / package A: labels written at ledger-write time (reason, category, kind, version, q_research, era)."""

from __future__ import annotations

import copy
import json
import subprocess
from pathlib import Path

import pytest

from config.pipeline_eras import era_for_ts
from orchestrator import categories, ledger, phases, version
from orchestrator.categories import normalize_category
from orchestrator.phases import common, p4_execution
from orchestrator.phases.p4_execution import below_reason
from orchestrator import polymarket_api as api
from datetime import datetime, timezone
from tests.orchestrator.conftest import QUOTE_HINTS

FIX = Path(__file__).parent / "fixtures" / "polymarket"
DATA = {"yes_price": 0.3, "volume": 10_000.0, "liquidity": 20_000.0, "days_to_resolution": 10}


# --- reason per binding cap ---------------------------------------------------------------------
@pytest.mark.parametrize("cap,reason", [
    (None, "below_edge_threshold"), ("min_edge", "below_edge_threshold"), ("low_confidence", "low_confidence"),
    ("kelly_nonpositive", "kelly_nonpositive"), ("kelly", "kelly_nonpositive"), ("min_order", "min_order"),
    ("event", "event_cap"), ("total", "total_cap"), ("liquidity", "liquidity_cap"), ("f_max", "f_max_cap"),
])
def test_below_reason_per_binding_cap(cap, reason):
    assert below_reason({"binding_cap": cap}) == reason


def test_below_reason_unknown_cap_raises():
    with pytest.raises(ValueError):
        below_reason({"binding_cap": "mystery"})


def test_phase4_below_edge_row_carries_real_reason_and_q_research(vault, monkeypatch):
    monkeypatch.setattr(p4_execution, "compute_allocation", lambda *a, **k: {
        "allocation_usd": 0.0, "side": "YES", "price": 0.32, "below_edge_threshold": True,
        "binding_cap": "kelly_nonpositive", "edge": -0.1, "error": None,
    })
    QUOTE_HINTS["m1"] = dict(DATA)
    phases.phase4_execution(vault, [{"market_id": "m1", "p_value": 0.31, "q_research": 0.28, "market_data": dict(DATA)}])
    (row,) = [r for r in ledger.iter_rows(vault) if r["market_id"] == "m1"]
    assert row["stage"] == "below_edge" and row["reason"] == "kelly_nonpositive"
    assert row["q_research"] == 0.28 and row["decision_kind"] == "full"


def test_phase4_row_without_q_research_omits_field(vault):
    QUOTE_HINTS["m2"] = dict(DATA)
    phases.phase4_execution(vault, [{"market_id": "m2", "p_value": 0.31, "market_data": dict(DATA)}])
    (row,) = [r for r in ledger.iter_rows(vault) if r["market_id"] == "m2"]
    assert "q_research" not in row


def test_phase4_traded_row_has_q_research(vault):
    QUOTE_HINTS["m3"] = dict(DATA)
    phases.phase4_execution(vault, [{"market_id": "m3", "p_value": 0.8, "q_research": 0.29, "market_data": dict(DATA)}])
    (row,) = [r for r in ledger.iter_rows(vault) if r["market_id"] == "m3"]
    assert row["stage"] == "traded" and row["q_research"] == 0.29


def test_offer_row_fields_carry_q_research():
    from orchestrator.phases.p4_approval import _offer_row_fields

    offer = {"offer_id": "o1", "resume": {"row": {"q_research": 0.2}}}
    assert _offer_row_fields(offer)["q_research"] == 0.2
    assert "q_research" not in _offer_row_fields({"offer_id": "o2", "resume": {"row": {}}})


# --- category -------------------------------------------------------------------------------------
@pytest.mark.parametrize("raw,group", [
    ("US Politics", "elections"), ("Fed Rates", "macro_fed"), ("Middle East", "geopolitics"), ("Bitcoin", "crypto"),
    ("NBA", "sports"), ("Pop Culture", "culture"), ("AI", "tech_ai"), ("Earnings", "business"),
    ("Software", "tech_ai"), ("World Cup", "sports"), ("Primaries", "elections"), ("Fed decision", "macro_fed"), ("Taiwan election", "elections"), ("zzz", "other"), ("", "other"), (None, "other"),
])
def test_normalize_category(raw, group):
    assert normalize_category(raw) == group
    assert group in categories.CATEGORY_GROUPS


def _gamma(**over):
    m = copy.deepcopy(json.loads((FIX / "market_binary_open.json").read_text()))
    m.update(over)
    return m


NOW = datetime(2026, 11, 1, tzinfo=timezone.utc)


def test_category_chain_prefers_market_then_event_then_tag():
    m = _gamma()
    m.pop("category", None)
    m["events"][0].pop("category", None)
    assert api.market_row_from_gamma(m, NOW)["category"] == "Primaries"  # HFC maps to other, All is generic
    m["events"][0]["category"] = "Event Cat"
    assert api.market_row_from_gamma(m, NOW)["category"] == "Event Cat"
    m["category"] = "Market Cat"
    assert api.market_row_from_gamma(m, NOW)["category"] == "Market Cat"


def test_category_absent_without_tags():
    m = _gamma()
    m.pop("tags", None)
    assert "category" not in api.market_row_from_gamma(m, NOW)


def test_ledger_fields_fall_back_to_triage_category():
    out = common._ledger_market_fields({"triage_category": "Crypto prices"})
    assert out["category"] == "Crypto prices" and out["category_group"] == "crypto"
    out = common._ledger_market_fields({"category": "Sports", "triage_category": "Crypto"})
    assert out["category_group"] == "sports"
    assert common._ledger_market_fields({})["category_group"] == "other"


def test_carry_filter_signals_copies_triage_category():
    md = common._carry_filter_signals({}, {"triage": {"category": "Politics"}})
    assert md["triage_category"] == "Politics"


# --- decision_kind ----------------------------------------------------------------------------
@pytest.mark.parametrize("stage,reason,kind", [
    ("gate_reject", "wide_spread", "filter"), ("triage_reject", None, "filter"),
    ("research_skip", "no_divergence", "quick"), ("research_skip", "sample_disagreement", "full"),
    ("below_edge", "min_order", "full"), ("traded", None, "full"), ("offer_pending", None, "full"),
    ("offer_declined", "x", "full"), ("shadow_research", None, "shadow"), ("triage_shadow", None, "shadow"),
    ("shadow_failed", None, "shadow"), ("resolution", None, "system"), ("post_mortem", None, "system"),
    ("signal_coverage", None, "system"), ("user_vote", None, "system"), ("arb_opportunity", None, "system"),
])
def test_decision_kind(stage, reason, kind):
    assert ledger.decision_kind(stage, reason) == kind


def test_decision_kind_total_over_stages():
    assert {ledger.decision_kind(s, None) for s in ledger.STAGES} <= {"filter", "quick", "full", "shadow", "system"}


def test_record_stamps_kind_and_version_without_overwriting(vault, monkeypatch):
    monkeypatch.setenv("PMBOT_CODE_VERSION", "abc123")
    version.reset_cache()
    row = ledger.record(vault, "mk", "research_skip", reason="no_divergence")
    assert row["decision_kind"] == "quick" and row["code_version"] == "abc123"
    row = ledger.record(vault, "mk", "traded", decision_kind="custom", code_version="v9")
    assert row["decision_kind"] == "custom" and row["code_version"] == "v9"
    version.reset_cache()


# --- code_version ---------------------------------------------------------------------------------
def test_code_version_env(monkeypatch):
    monkeypatch.setenv("PMBOT_CODE_VERSION", "envver")
    version.reset_cache()
    assert version.code_version() == "envver"
    version.reset_cache()


def test_code_version_git_then_cached(monkeypatch):
    monkeypatch.delenv("PMBOT_CODE_VERSION", raising=False)
    version.reset_cache()
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        assert cmd[:3] == ["git", "-c", f"safe.directory={version._ROOT}"]
        return subprocess.CompletedProcess(cmd, 0, stdout="deadbee\n", stderr="")

    monkeypatch.setattr(version.subprocess, "run", fake_run)
    assert version.code_version() == "deadbee" and version.code_version() == "deadbee"
    assert len(calls) == 1
    version.reset_cache()


@pytest.mark.parametrize("boom", [True, False])
def test_code_version_unknown(monkeypatch, boom):
    monkeypatch.delenv("PMBOT_CODE_VERSION", raising=False)
    version.reset_cache()

    def fake_run(cmd, **kw):
        if boom:
            raise OSError("no git")
        return subprocess.CompletedProcess(cmd, 128, stdout="", stderr="fatal")

    monkeypatch.setattr(version.subprocess, "run", fake_run)
    assert version.code_version() == "unknown"
    version.reset_cache()


# --- eras -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("ts,era", [
    ("2025-01-01T00:00:00Z", "old"), ("2026-11-19T21:07:59Z", "old"), ("2026-11-19T21:08:00Z", "crux_v1"),
    ("2026-11-20T16:46:59+00:00", "crux_v1"), ("2026-11-20T16:47:00Z", "crux_conf_v1"),
    ("2026-11-21T14:05:00Z", "judge_ab"), ("2026-11-22T13:01:59Z", "judge_ab"),
    ("2026-11-22T13:02:00Z", "judge_fix"), ("2026-11-29T19:00:59Z", "judge_fix"),
    ("2026-11-29T19:01:00Z", "scout_quick"),
    ("2027-06-01T00:00:00Z", "scout_quick"),
    ("2026-11-22T13:02:00", "judge_fix"),
])
def test_era_for_ts(ts, era):
    assert era_for_ts(ts) == era


def test_tag_pick_prefers_mapped_label_else_first_non_generic():
    tags = [{"label": "All"}, {"label": "HFC"}, {"label": "Primaries"}]
    assert categories.first_specific_tag(tags) == "Primaries"
    assert categories.first_specific_tag([{"label": "All"}, {"label": "HFC"}, {"label": "Zed"}]) == "HFC"
    assert categories.first_specific_tag([{"label": "All"}], None) is None


def test_list_candidates_sends_include_tag():
    seen = []

    def handler(url, p):
        seen.append(p)
        return {"markets": [], "next_cursor": None}

    from tests.orchestrator.test_polymarket_api import install

    install(handler)
    api.list_candidates(limit=1)
    assert seen and seen[0]["include_tag"] == "true"
