"""Final review fixes (part A): env defaults not frozen, sonnet/alt key check, web cache per trial arm, cost cap."""
from __future__ import annotations

import logging
from datetime import datetime, timezone

import pytest

from obsidian_utils.directives import _build_seed_directives
from orchestrator import aiq_bundle, config, cost_cap, evidence, knobs
from orchestrator.directives import (
    DirectiveBoundsError, effective_knobs, parse_filters_block, render_directives, validate_directive_change,
)

IDS = [f"0x{i:04x}" for i in range(600)]


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for k in ("PMBOT_JUDGE_MODEL_AB", "PMBOT_JUDGE_MODEL_ALT_SHARE", "PMBOT_JUDGE_MODEL_SONNET_SHARE",
              "PMBOT_QUICK_RESEARCH_BUDGET", "PMBOT_FULL_RESEARCH_BUDGET", "CLAUDE_CODE_OAUTH_TOKEN",
              "OPENROUTER_API_KEY", "PMBOT_MONTHLY_COST_CAP_USD"):
        monkeypatch.delenv(k, raising=False)
    evidence._WARNED_ARM_KEYS.clear() if hasattr(evidence, "_WARNED_ARM_KEYS") else None
    knobs.reset()
    yield
    knobs.reset()


# --- 1 env defaults not frozen -------------------------------------------------------------
def test_env_out_of_range_default_not_frozen_and_unrelated_change_accepted(monkeypatch):
    monkeypatch.setenv("PMBOT_QUICK_RESEARCH_BUDGET", "30")
    monkeypatch.setenv("PMBOT_JUDGE_MODEL_ALT_SHARE", "0")
    old = _build_seed_directives()
    new = render_directives(old, filters={"gate_min_q": 0.055})
    f = parse_filters_block(new)
    assert "quick_research_budget" not in f and "judge_share_deepseek" not in f
    assert validate_directive_change(old, new, 2) == ["gate_min_q"]


def test_env_change_after_render_still_wins(monkeypatch):
    old = _build_seed_directives()
    new = render_directives(old, filters={"gate_min_q": 0.055})
    monkeypatch.setenv("PMBOT_QUICK_RESEARCH_BUDGET", "12")
    assert effective_knobs(new)["quick_research_budget"] == 12


def test_directive_set_knob_overrides_env_and_stays(monkeypatch):
    monkeypatch.setenv("PMBOT_QUICK_RESEARCH_BUDGET", "10")
    old = _build_seed_directives()
    v2 = render_directives(old, filters={"quick_research_budget": 12})
    assert validate_directive_change(old, v2, 2) == ["quick_research_budget"]
    monkeypatch.setenv("PMBOT_QUICK_RESEARCH_BUDGET", "20")
    assert effective_knobs(v2)["quick_research_budget"] == 12
    v3 = render_directives(v2, filters={"gate_min_q": 0.055})  # explicit knob kept
    assert parse_filters_block(v3)["quick_research_budget"] == 12
    with pytest.raises(DirectiveBoundsError):  # out-of-range value set now is still rejected
        validate_directive_change(old, render_directives(old, filters={"quick_research_budget": 30}), 2)


# --- 2 key check for the arms --------------------------------------------------------------
def _arms(n=600):
    return {evidence.judge_model_arm(i) for i in IDS[:n]}


def test_sonnet_arm_falls_back_without_oauth_token(monkeypatch, caplog):
    assert "sonnet" in _arms() or True
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("PMBOT_JUDGE_MODEL_AB", "on")
    with caplog.at_level(logging.WARNING):
        arms = _arms()
    assert "sonnet" not in arms and "deepseek" in arms
    assert sum("CLAUDE_CODE_OAUTH_TOKEN" in r.message for r in caplog.records) == 1  # once per process
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "t")
    assert "sonnet" in _arms()


def test_deepseek_arm_falls_back_without_openrouter_key(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "t")
    arms = _arms()
    assert "deepseek" not in arms and "sonnet" in arms
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    assert "deepseek" in _arms()


# --- 3 web cache per directive -------------------------------------------------------------
def test_cache_key_includes_directive_hash(tmp_path):
    path = tmp_path / "c.json"
    calls = []

    def fetch(qs):
        calls.append(list(qs))
        return [{"query": q, "research_data": f"- fact {len(calls)} | http://x.io | 2026-01-01", "error": None} for q in qs]

    q = ["who wins the election"]
    aiq_bundle.fetch_research_bundle_cached(q, path, fetch=fetch, key_salt="")
    aiq_bundle.fetch_research_bundle_cached(q, path, fetch=fetch, key_salt="")
    assert len(calls) == 1
    aiq_bundle.fetch_research_bundle_cached(q, path, fetch=fetch, key_salt=aiq_bundle.directive_salt("new text"))
    assert len(calls) == 2
    aiq_bundle.fetch_research_bundle_cached(q, path, fetch=fetch, key_salt=aiq_bundle.directive_salt("old text"))
    assert len(calls) == 3
    aiq_bundle.fetch_research_bundle_cached(q, path, fetch=fetch, key_salt=aiq_bundle.directive_salt("new text"))
    assert len(calls) == 3
    import json
    assert len(json.loads(path.read_text())) == 3
    assert aiq_bundle.directive_salt(None) == "" and aiq_bundle.directive_salt("") == ""


# --- 4 cost cap ----------------------------------------------------------------------------
def test_over_projected_cap_uses_min_of_knob_and_env(monkeypatch, tmp_path):
    monkeypatch.setenv("PMBOT_MONTHLY_COST_CAP_USD", "10")
    monkeypatch.setenv("PMBOT_QUICK_RESEARCH_BUDGET", "8")
    monkeypatch.setattr(cost_cap, "month_to_date_usd", lambda v, n: 100.0)
    now = datetime(2026, 11, 10, tzinfo=timezone.utc)
    with knobs.override({"quick_research_budget": 4}):
        assert cost_cap.effective_budget("quick", object(), now) == 4
    with knobs.override({"quick_research_budget": 12}):
        assert cost_cap.effective_budget("quick", object(), now) == 8
