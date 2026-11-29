"""Stage 3 task 4: group B knobs (extreme-price guard, confidence thresholds)."""
from __future__ import annotations

import pytest

from orchestrator import knobs, ledger, phases
from orchestrator.confidence import compute_confidence
from orchestrator.phases import p3_full, p3_queue
from tests.orchestrator.test_confidence_level import _GOOD
from tests.orchestrator.test_locale_and_guards import _ThinWorld
from tests.orchestrator.test_research_redesign import _seed, _skips


def test_extreme_guard_off_at_defaults():
    k = knobs.snapshot()
    for q, p in [(0.05, 0.45), (0.95, 0.55), (0.5, 0.9)]:
        assert not p3_full.extreme_disagreement(p, q, k["extreme_q_band"], k["extreme_max_gap"])


def test_extreme_guard_unit_fires():
    assert p3_full.extreme_disagreement(0.40, 0.08, 0.15, 0.25)
    assert not p3_full.extreme_disagreement(0.40, 0.30, 0.15, 0.25)  # q not extreme
    assert not p3_full.extreme_disagreement(0.30, 0.08, 0.15, 0.25)  # gap 0.22 within
    assert not p3_full.extreme_disagreement(0.40, None, 0.15, 0.25)


def test_extreme_guard_fires(monkeypatch, vault):
    w = _ThinWorld(monkeypatch, vault)
    w.market("a", 0.08)
    _seed(vault, "a")
    w.dr_p = 0.40  # gap 0.32 < research_max_q_gap 0.40
    with knobs.override({"extreme_q_band": 0.15, "extreme_max_gap": 0.25}):
        assert phases.phase3_qualitative_pipeline(vault, runner=w.runner) == []
    assert [s["reason"] for s in _skips(vault, "a")] == ["extreme_disagreement"]
    assert vault.read_filter_log("a")["research_state"]["outcome"] == "extreme_disagreement"
    assert "extreme_disagreement" in p3_queue._SKIP_OUTCOMES
    assert ledger.decision_kind("research_skip", "extreme_disagreement") == "full"


def test_confidence_thresholds_from_knobs():
    assert compute_confidence(**{**_GOOD, "spread": 0.09})["confidence_level"] == "medium"
    with knobs.override({"conf_low_spread": 0.08, "conf_high_spread": 0.05}):
        assert compute_confidence(**{**_GOOD, "spread": 0.09})["confidence_level"] == "low"
    with knobs.override({"conf_high_max_unanswered": 0}):
        assert compute_confidence(**_GOOD)["confidence_level"] == "medium"
    with knobs.override({"conf_high_official_share": 0.60}):
        assert compute_confidence(**_GOOD)["confidence_level"] == "medium"
    with knobs.override({"conf_low_official_share": 0.55, "conf_high_official_share": 0.60}):
        assert compute_confidence(**_GOOD)["confidence_level"] == "low"


def test_confidence_defaults_unchanged():
    import config.trading_constants as tc
    k = knobs.snapshot()
    assert k["conf_low_spread"] == tc.CONFIDENCE_LOW_SPREAD_MIN
    assert k["conf_low_official_share"] == tc.CONFIDENCE_LOW_OFFICIAL_SHARE_MAX
    assert k["conf_high_official_share"] == tc.CONFIDENCE_HIGH_OFFICIAL_SHARE_MIN
    assert k["conf_high_spread"] == tc.CONFIDENCE_HIGH_SPREAD_MAX
    assert k["conf_high_max_unanswered"] == tc.CONFIDENCE_HIGH_UNANSWERED_MAX
    assert compute_confidence(**_GOOD)["confidence_level"] == "high"
