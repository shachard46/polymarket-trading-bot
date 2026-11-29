"""Stage 3 task 1: the Overseer settings registry and its validation."""
from __future__ import annotations

import pytest

import config.trading_constants as tc
from config import overseer_knobs as ok
from config.overseer_knobs import BOUNDS, CROSS_KNOB_RULES, KNOBS, knob_defaults
from orchestrator import config as oc
from orchestrator.categories import CATEGORY_GROUPS
from orchestrator.directives import (
    DirectiveBoundsError, extract_filter_directives, validate_directive_change,
)

OWNER_ONLY = {
    "LAMBDA", "PAPER_LAMBDA", "MIN_EDGE", "PAPER_MIN_EDGE", "F_MAX", "LIQ_FRAC", "KELLY_FRAC",
    "CONFIDENCE_WEIGHTS", "PAPER_TRADE_MODE", "MAX_KNOBS_CHANGED_PER_RUN", "KNOB_COOLDOWN_VERSIONS",
}


def doc(**knobs) -> str:
    block = "\n".join(f"  {k}: {v}" for k, v in knobs.items()) or "  {}"
    return (
        "---\ntitle: Active Directives\nversion: 1\n---\n\n# Active Directives\n\n"
        "## Research Protocol\n\nBody.\n\n## Filter Weightings\n\n```yaml\nfilters:\n"
        f"{block}\n```\n\n## Risk Constraints\n\nx\n\n## Output Requirements\n\nx\n"
    )


def test_registry_defaults_equal_constants():
    d = knob_defaults()
    assert set(d) == set(KNOBS)
    for k in ("gate_min_q", "gate_max_q", "min_days_to_resolution", "max_days_to_resolution",
              "research_max_quick_width", "research_max_sample_spread", "research_max_q_gap",
              "research_thin_evidence_max_gap"):
        assert d[k] == tc.FILTERS[k]
    assert d["concentrated_top1_supply"] == tc.MANIP["concentrated_top1_supply"]
    assert d["concentrated_top3_supply"] == tc.MANIP["concentrated_top3_supply"]
    assert d["wide_spread_max"] == tc.MANIP["wide_spread_max"]
    assert d["suspicious_move"] == tc.MANIP["suspicious_move_min_abs_change"]
    assert d["ramp_thin_move"] == tc.INTEGRITY["ramp_thin_min_move"]
    assert d["wallet_dominated_top1"] == tc.INTEGRITY["wallet_dom_top1_share"]
    assert d["research_refresh_price_move"] == tc.RESEARCH_REFRESH_PRICE_MOVE
    assert d["research_min_ttl_hours"] == tc.RESEARCH_MIN_TTL_HOURS
    assert d["research_max_web_calls"] == tc.RESEARCH_MAX_WEB_CALLS
    assert d["gap_max_queries"] == tc.GAP_MAX_QUERIES
    assert d["crux_count_full_max"] == tc.CRUX_COUNT["full"][1]
    assert d["evidence_stale_days"] == tc.EVIDENCE_STALE_DAYS
    assert d["conf_low_spread"] == tc.CONFIDENCE_LOW_SPREAD_MIN
    assert d["conf_low_official_share"] == tc.CONFIDENCE_LOW_OFFICIAL_SHARE_MAX
    assert d["conf_high_official_share"] == tc.CONFIDENCE_HIGH_OFFICIAL_SHARE_MIN
    assert d["conf_high_spread"] == tc.CONFIDENCE_HIGH_SPREAD_MAX
    assert d["conf_high_max_unanswered"] == tc.CONFIDENCE_HIGH_UNANSWERED_MAX
    assert d["shadow_rate"] == tc.SHADOW_RATE
    assert d["triage_shadow_rate"] == tc.TRIAGE_SHADOW_RATE
    assert d["price_watch_big_move"] == tc.PRICE_WATCH["big_move"]
    from orchestrator import gate
    assert d["max_gate_fails"] == gate.MAX_FAILS
    assert d["judge_share_deepseek"] == oc.judge_model_alt_share()
    assert d["judge_share_sonnet"] == oc.judge_model_sonnet_share()
    assert d["quick_research_budget"] == oc.quick_research_budget()
    assert d["full_research_budget"] == oc.full_research_budget()
    for g in CATEGORY_GROUPS:
        assert d[f"category_weight_{g}"] == 1.0
    assert (d["queue_weight_soon"], d["queue_weight_quiet"], d["queue_weight_size"]) == (1.0, 0.0, 0.0)


def test_d_defaults_follow_env(monkeypatch):
    monkeypatch.setenv("PMBOT_JUDGE_MODEL_ALT_SHARE", "0.4")
    monkeypatch.setenv("PMBOT_FULL_RESEARCH_BUDGET", "5")
    d = knob_defaults()
    assert d["judge_share_deepseek"] == 0.4 and d["full_research_budget"] == 5


def test_every_default_inside_range():
    for k, kn in KNOBS.items():
        assert kn.min <= kn.default <= kn.max, k
        assert (kn.max_step_frac is None) != (kn.max_step_abs is None), k


def test_owner_only_names_absent():
    names = {n.lower() for n in KNOBS}
    assert not {n.lower() for n in OWNER_ONLY} & names
    assert not any("lambda" in n or "kelly" in n or n.endswith("min_edge") for n in names)


def test_bounds_shape_backcompat():
    assert BOUNDS is tc.BOUNDS
    for k in ("gate_min_q", "gate_max_q", "min_days_to_resolution", "max_days_to_resolution",
              "research_max_quick_width", "research_max_sample_spread", "research_max_q_gap"):
        b = BOUNDS[k]
        assert {"min", "max", "max_step_frac"} <= set(b)
        assert b["max_step_frac"] == tc.BOUND_MAX_STEP_FRAC
    assert (BOUNDS["gate_min_q"]["min"], BOUNDS["gate_min_q"]["max"]) == (0.03, 0.15)


def test_abs_step_enforced():
    base = doc(suspicious_move=0.15)
    with pytest.raises(DirectiveBoundsError):
        validate_directive_change(base, doc(suspicious_move=0.20), 5)
    assert validate_directive_change(base, doc(suspicious_move=0.18), 5) == ["suspicious_move"]


def test_int_knob_step():
    with pytest.raises(DirectiveBoundsError):
        validate_directive_change(doc(), doc(max_gate_fails=8), 5)
    assert validate_directive_change(doc(), doc(max_gate_fails=7), 5) == ["max_gate_fails"]


def test_out_of_range_and_unknown_rejected():
    with pytest.raises(DirectiveBoundsError):
        validate_directive_change(doc(), doc(suspicious_move=0.9), 5)
    with pytest.raises(DirectiveBoundsError):
        validate_directive_change(doc(), doc(lambda_=0.5), 5)


def test_cross_rule_judge_shares():
    old = doc(judge_share_deepseek=0.7, judge_share_sonnet=0.3)
    # 0.7 -> 0.7 unchanged; raising sonnet to 0.4 breaks the sum (step 0.1 ok)
    with pytest.raises(DirectiveBoundsError, match="judge_share"):
        validate_directive_change(old, doc(judge_share_deepseek=0.7, judge_share_sonnet=0.4), 5)


def test_cross_rules_return_text():
    assert any(r({**knob_defaults(), "conf_high_spread": 0.09, "conf_low_spread": 0.06}) for r in CROSS_KNOB_RULES)
    assert all(r(knob_defaults()) is None for r in CROSS_KNOB_RULES)
    zero = {**knob_defaults(), "queue_weight_soon": 0.0}
    assert any(r(zero) for r in CROSS_KNOB_RULES)


def test_extract_defaults_when_absent():
    old = doc(gate_min_q=0.05, gate_max_q=0.95)
    got = extract_filter_directives(old)
    d = knob_defaults()
    for k, v in d.items():
        assert got[k] == v, k
    assert extract_filter_directives("") ["suspicious_move"] == d["suspicious_move"]


def test_extract_reads_new_knob():
    assert extract_filter_directives(doc(suspicious_move=0.18))["suspicious_move"] == 0.18
