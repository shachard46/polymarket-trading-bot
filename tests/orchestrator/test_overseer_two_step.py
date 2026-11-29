"""Stage 3 task 8: two-step Overseer (investigate, then decide) and the weekly rhythm."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from config.trading_constants import OVERSEER_MAX_INTERVAL_SEC
from orchestrator import ledger, notebook as nbk, phases
from orchestrator.config import DEFAULT_OVERSEER_MIN_NEW_RESOLVED
from orchestrator.directives import effective_knobs
from tests.orchestrator.test_learning_loop import add_resolutions, fm_of, vault  # noqa: F401  (vault is a fixture)

ADD = {"op": "add", "statement": "Research beats the market in crypto.",
       "test": {"kind": "model_vs_market", "slice": {"category_group": "crypto"}}}


class TwoStep:
    """Records roles; the investigator and the decide step answer with the given dicts."""

    def __init__(self, inv: dict | None = None, dec: dict | None = None, fail_inv: bool = False):
        self.inv = {"investigate": [], "stats_sections": [], "notebook_updates": [], "error": None} | (inv or {})
        self.dec = {
            "filters": {}, "research_protocol": None, "risk_constraints": None, "output_requirements": None,
            "agent_sections": {}, "trial_decisions": [], "hypothesis_ids": [], "notebook_updates": [],
            "proposal": {}, "rationale": "r", "error": None,
        } | (dec or {})
        self.fail_inv = fail_inv
        self.roles: list[str] = []
        self.payloads: dict[str, dict[str, Any]] = {}

    def __call__(self, role: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.roles.append(role)
        self.payloads[role] = payload
        if role == "overseer_investigator":
            if self.fail_inv:
                return {"investigate": [], "stats_sections": [], "notebook_updates": [], "error": "boom"}
            return self.inv
        assert role == "overseer"
        return self.dec


@pytest.fixture()
def trigger(vault):
    add_resolutions(vault, DEFAULT_OVERSEER_MIN_NEW_RESOLVED)
    return vault


def test_two_calls_in_order(trigger):
    run = TwoStep()
    phases.phase6_macro_learning_loop(trigger, runner=run)
    assert run.roles == ["overseer_investigator", "overseer"]
    assert {"digest", "notebook", "bounds", "current_directives", "resolved_by_kind"} <= set(run.payloads["overseer_investigator"])
    assert "stats_md" not in run.payloads["overseer"]  # reachable only through requested sections
    assert fm_of(trigger)["last_overseer_at"]


def test_floor_blocks_change_keeps_notes(trigger, caplog):
    run = TwoStep(inv={"notebook_updates": [ADD]}, dec={"filters": {"research_max_q_gap": 0.36}, "hypothesis_ids": ["h1"]})
    with caplog.at_level("WARNING"):
        phases.phase6_macro_learning_loop(trigger, runner=run)
    assert effective_knobs(trigger.read_directives())["research_max_q_gap"] == 0.4  # blocked: h1 has one run only
    assert "floor" in caplog.text
    assert [h.id for h in trigger.read_notebook().hypotheses] == ["h1"]  # notes kept
    assert fm_of(trigger)["last_overseer_at"]  # the run happened
    assert ledger.current_directive_version(trigger) == 1


def test_floor_met_change_applies(trigger, monkeypatch):
    monkeypatch.setattr(nbk, "meets_floor", lambda h: True)
    run = TwoStep(inv={"notebook_updates": [ADD]}, dec={"filters": {"research_max_q_gap": 0.36}, "hypothesis_ids": ["h1"]})
    phases.phase6_macro_learning_loop(trigger, runner=run)
    assert effective_knobs(trigger.read_directives())["research_max_q_gap"] == 0.36
    assert ledger.current_directive_version(trigger) == 2


def test_floor_needs_a_cited_hypothesis(trigger, monkeypatch):
    monkeypatch.setattr(nbk, "meets_floor", lambda h: True)
    run = TwoStep(inv={"notebook_updates": [ADD]}, dec={"filters": {"research_max_q_gap": 0.36}, "hypothesis_ids": []})
    phases.phase6_macro_learning_loop(trigger, runner=run)
    assert ledger.current_directive_version(trigger) == 1


def test_weekly_trigger(vault):
    run = TwoStep()
    old = (datetime.now(timezone.utc) - timedelta(seconds=OVERSEER_MAX_INTERVAL_SEC + 60)).isoformat()
    vault.patch_directives_frontmatter({"last_overseer_at": old})
    phases.phase6_macro_learning_loop(vault, runner=run)  # zero new resolutions
    assert run.roles == ["overseer_investigator", "overseer"]
    recent = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
    vault.patch_directives_frontmatter({"last_overseer_at": recent})
    phases.phase6_macro_learning_loop(vault, runner=run)
    assert len(run.roles) == 2


def test_resolution_trigger_still_works(vault):
    run = TwoStep()
    add_resolutions(vault, DEFAULT_OVERSEER_MIN_NEW_RESOLVED - 1)
    phases.phase6_macro_learning_loop(vault, runner=run)
    assert run.roles == []
    add_resolutions(vault, 1, "extra")
    phases.phase6_macro_learning_loop(vault, runner=run)
    assert run.roles == ["overseer_investigator", "overseer"]


def test_investigator_failure_skips_run_safely(trigger):
    before = trigger.read_directives()
    run = TwoStep(inv={"notebook_updates": [ADD]}, fail_inv=True)
    phases.phase6_macro_learning_loop(trigger, runner=run)
    assert run.roles == ["overseer_investigator"]
    assert trigger.read_directives() == before
    assert "last_overseer_at" not in fm_of(trigger)
    assert trigger.read_notebook().hypotheses == []


def test_details_reach_decide_call(trigger):
    run = TwoStep(inv={"investigate": [{"slice": {"category_group": "crypto"}, "why": "look"}],
                       "stats_sections": ["Model vs market"]})
    phases.phase6_macro_learning_loop(trigger, runner=run)
    details = run.payloads["overseer"]["details"]
    assert set(details) >= {"slices", "stats_sections", "warnings"}
    assert details["slices"][0]["slice"] == {"category_group": "crypto", "era": "current"} or details["slices"][0]["why"] == "look"


def test_trial_decisions_called_after_notebook(trigger, monkeypatch):
    seen = {}

    def fake(vault, decisions, *, hypothesis_ids=None, check_only=False):
        seen["nb"] = [h.id for h in vault.read_notebook().hypotheses]
        seen["args"] = (decisions, hypothesis_ids)
        return [], []

    monkeypatch.setattr("orchestrator.directives.apply_trial_decisions", fake)
    run = TwoStep(inv={"notebook_updates": [ADD]},
                  dec={"trial_decisions": [{"agent": "judge", "action": "drop"}], "hypothesis_ids": ["h1"]})
    phases.phase6_macro_learning_loop(trigger, runner=run)
    assert seen["nb"] == ["h1"] and seen["args"] == ([{"agent": "judge", "action": "drop"}], ["h1"])
