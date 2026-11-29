"""Stage 3 task 5: groups C, D, E read from the knobs accessor; cost cap on budgets."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

import pytest

import config.trading_constants as tc
from config.overseer_knobs import KNOBS
from obsidian_utils import ObsidianManager
from orchestrator import config as oc
from orchestrator import cost_cap, evidence, knobs, price_watch
from orchestrator.directives import DirectiveBoundsError, validate_directive_change
from orchestrator.phases import p2_routing, p3_research, research_state

IDS = [f"0x{i:04x}" for i in range(400)]
NOW = datetime(2026, 11, 15, 12, 0, tzinfo=timezone.utc)  # day 15 of a 30-day month


@pytest.fixture()
def vault(tmp_path, monkeypatch):
    monkeypatch.setenv("PMBOT_VAULT_PATH", str(tmp_path))
    v = ObsidianManager(vault_base=tmp_path)
    v.cold_start_protocol()
    return v


def _usage(vault, rows):
    p = vault._dirs["ledger"] / "llm_usage.jsonl"
    p.write_text("".join(json.dumps(r) + "\n" for r in rows))


def _doc(**kn):
    block = "\n".join(f"  {k}: {v}" for k, v in kn.items()) or "  {}"
    return (
        "---\ntitle: Active Directives\nversion: 1\n---\n\n# Active Directives\n\n"
        "## Research Protocol\n\nBody.\n\n## Filter Weightings\n\n```yaml\nfilters:\n"
        f"{block}\n```\n\n## Risk Constraints\n\nx\n\n## Output Requirements\n\nx\n"
    )


def test_defaults_unchanged_cde(monkeypatch):
    for k in ("PMBOT_JUDGE_MODEL_ALT_SHARE", "PMBOT_JUDGE_MODEL_SONNET_SHARE",
              "PMBOT_QUICK_RESEARCH_BUDGET", "PMBOT_FULL_RESEARCH_BUDGET"):
        monkeypatch.delenv(k, raising=False)
    assert knobs.get("crux_count_full_max") == tc.CRUX_COUNT["full"][1]
    assert knobs.get("research_max_web_calls") == tc.RESEARCH_MAX_WEB_CALLS
    assert knobs.get("gap_max_queries") == tc.GAP_MAX_QUERIES
    assert knobs.get("research_min_ttl_hours") == tc.RESEARCH_MIN_TTL_HOURS
    assert knobs.get("research_refresh_price_move") == tc.RESEARCH_REFRESH_PRICE_MOVE
    assert knobs.get("evidence_stale_days") == tc.EVIDENCE_STALE_DAYS
    assert knobs.get("judge_share_deepseek") == tc.JUDGE_MODEL_ALT_SHARE_DEFAULT
    assert knobs.get("judge_share_sonnet") == tc.JUDGE_MODEL_SONNET_SHARE_DEFAULT
    assert knobs.get("quick_research_budget") == oc.quick_research_budget() == 8
    assert knobs.get("full_research_budget") == oc.full_research_budget() == 3
    assert knobs.get("shadow_rate") == tc.SHADOW_RATE
    assert knobs.get("triage_shadow_rate") == tc.TRIAGE_SHADOW_RATE
    assert knobs.get("price_watch_big_move") == tc.PRICE_WATCH["big_move"]
    # readers at defaults
    assert research_state.research_ttl_hours(0) == tc.RESEARCH_MIN_TTL_HOURS
    assert [evidence.judge_model_arm(i) for i in IDS] == [
        evidence.judge_model_arm(i) for i in IDS
    ]
    assert any(evidence.is_shadow(i) for i in IDS)
    assert any(p2_routing.is_triage_shadow(i) for i in IDS)


def test_judge_share_knob_overrides_env(vault, monkeypatch, caplog):
    monkeypatch.setenv("PMBOT_JUDGE_MODEL_ALT_SHARE", "0.6")
    monkeypatch.setenv("PMBOT_JUDGE_MODEL_SONNET_SHARE", "0.3")
    before = {i: evidence.judge_model_arm(i) for i in IDS}
    assert 0.5 < sum(a == "deepseek" for a in before.values()) / len(IDS) < 0.7
    (vault._dirs["system"] / "active_directives.md").write_text(_doc(judge_share_deepseek=0.2))
    with caplog.at_level(logging.INFO, logger="orchestrator.knobs"):
        knobs.refresh(vault)
    text = caplog.text
    assert "judge_share_deepseek" in text and "directive" in text
    assert "judge_share_sonnet" in text and "env" in text  # sonnet env set, no directive: env wins
    after = [evidence.judge_model_arm(i) for i in IDS]
    assert 0.12 < after.count("deepseek") / len(IDS) < 0.28
    # banding keeps its layout: deepseek is still the lowest hash band
    assert all(b == "deepseek" for i, b in before.items() if after[IDS.index(i)] == "deepseek")


def test_env_out_of_range_used_with_warning_and_unrelated_change_ok(vault, monkeypatch, caplog):
    monkeypatch.setenv("PMBOT_FULL_RESEARCH_BUDGET", "30")  # knob max is 12
    with caplog.at_level(logging.WARNING, logger="orchestrator.knobs"):
        got = knobs.refresh(vault)
    assert got["full_research_budget"] == 30
    assert "full_research_budget" in caplog.text and any(r.levelno == logging.WARNING for r in caplog.records)
    # an unrelated knob change must not be rejected because of the out-of-range env default
    old, new = _doc(), _doc(suspicious_move=0.18)
    assert validate_directive_change(old, new, 5) == ["suspicious_move"]
    # a directive on that knob itself must still land inside the range
    with pytest.raises(DirectiveBoundsError):
        validate_directive_change(old, _doc(full_research_budget=20), 5)


def test_knob_overrides_readers():
    with knobs.override({"research_min_ttl_hours": 72}):
        assert research_state.research_ttl_hours(0) == 72
    with knobs.override({"research_refresh_price_move": 0.04}):
        state = {"at": NOW.isoformat(), "ttl_hours": 48, "q": 0.50}
        assert research_state._attempt_cooldown_active(state, 0.56, NOW) is False
    state = {"at": NOW.isoformat(), "ttl_hours": 48, "q": 0.50}
    assert research_state._attempt_cooldown_active(state, 0.56, NOW) is True
    with knobs.override({"shadow_rate": 0.30}):
        assert sum(evidence.is_shadow(i) for i in IDS) > sum(evidence.is_shadow(i) for i in IDS[:0]) + 80
    with knobs.override({"triage_shadow_rate": 0.30}):
        assert sum(p2_routing.is_triage_shadow(i) for i in IDS) > 80


def test_crux_max_and_web_gap_knobs():
    row = {"market_id": "m", "market_title": "Will X?", "market_data": {"end_date": "2027-01-01"}}
    cr = [{"role": "evidence", "question": f"q{i}?", "queries": [f"a{i}"]} for i in range(12)]
    n_def = len(p3_research._normalize_cruxes(cr, row, "2026-11-29", "full"))
    assert n_def <= 8
    with knobs.override({"crux_count_full_max": 6}):
        assert len(p3_research._normalize_cruxes(cr, row, "2026-11-29", "full")) <= 6
    cruxes = [{"crux_id": f"c{i}", "queries": [f"a{i}", f"b{i}"], "source": "web"} for i in range(3)]
    jobs_3 = p3_research._initial_jobs(cruxes, p3_research.WebBudget(6))
    with knobs.override({"gap_max_queries": 1}):
        jobs_1 = p3_research._initial_jobs(cruxes, p3_research.WebBudget(6))
    assert len(jobs_1) > len(jobs_3)


def test_stale_days_knob():
    bundle = [{"research_data": "- fact | https://a.com/x | 2026-01-01", "query": "q"}]
    base = evidence.label_bundle(bundle, "2026-11-29")
    assert "STALE" in json.dumps(base)  # 332 days > 180
    with knobs.override({"evidence_stale_days": 365}):
        assert "STALE" not in json.dumps(evidence.label_bundle(bundle, "2026-11-29"))


def test_big_move_knob():
    anchor = {
        "market_id": "m", "event_id": "e", "category_group": "other", "group": "full_research",
        "anchor_ts": NOW.isoformat(), "ts": NOW, "q0": 0.50, "p": 0.60, "directive_version": 1,
        "code_version": "x", "end_date": None,
    }
    t0 = int(NOW.timestamp())
    path = [(t0, 0.50), (t0 + 86400 - 10, 0.59)]
    assert price_watch.checkpoint_row(anchor, path, "1d", NOW + timedelta(days=2))["big_move"] is False
    with knobs.override({"price_watch_big_move": 0.08}):
        assert price_watch.checkpoint_row(anchor, path, "1d", NOW + timedelta(days=2))["big_move"] is True


def test_cap_config_getter(monkeypatch):
    monkeypatch.delenv("PMBOT_MONTHLY_COST_CAP_USD", raising=False)
    assert oc.monthly_cost_cap_usd() is None
    monkeypatch.setenv("PMBOT_MONTHLY_COST_CAP_USD", "120.5")
    assert oc.monthly_cost_cap_usd() == 120.5
    for bad in ("abc", "-3", "nan", "0"):
        monkeypatch.setenv("PMBOT_MONTHLY_COST_CAP_USD", bad)
        with pytest.raises(ValueError):
            oc.monthly_cost_cap_usd()


def test_month_to_date(vault):
    _usage(vault, [
        {"ts": "2026-11-02T00:00:00+00:00", "cost_usd": 4.0},
        {"ts": "2026-11-10T00:00:00+00:00", "cost_usd": None},
        {"ts": "2026-10-30T00:00:00+00:00", "cost_usd": 99.0},
    ])
    assert cost_cap.month_to_date_usd(vault, NOW) == 4.0
    assert cost_cap.price_missing_count(vault, NOW) == 1


def test_budget_no_cap_cannot_raise(vault, monkeypatch):
    monkeypatch.delenv("PMBOT_MONTHLY_COST_CAP_USD", raising=False)
    with knobs.override({"full_research_budget": 6, "quick_research_budget": 4}):
        assert cost_cap.effective_budget("full", vault, NOW) == 3   # env default 3, knob 6 capped
        assert cost_cap.effective_budget("quick", vault, NOW) == 4  # lowering is allowed


def test_budget_over_projected_cap_falls_back(vault, monkeypatch, caplog):
    monkeypatch.setenv("PMBOT_MONTHLY_COST_CAP_USD", "50")
    _usage(vault, [{"ts": "2026-11-05T00:00:00+00:00", "cost_usd": 30.0}])  # 30/15*30 = 60 > 50
    with knobs.override({"full_research_budget": 6}):
        with caplog.at_level(logging.INFO, logger="orchestrator.cost_cap"):
            assert cost_cap.effective_budget("full", vault, NOW) == 3
    assert "cap" in caplog.text


def test_budget_under_cap_uses_knob(vault, monkeypatch):
    monkeypatch.setenv("PMBOT_MONTHLY_COST_CAP_USD", "500")
    _usage(vault, [{"ts": "2026-11-05T00:00:00+00:00", "cost_usd": 30.0}])
    with knobs.override({"full_research_budget": 6}):
        assert cost_cap.effective_budget("full", vault, NOW) == 6
