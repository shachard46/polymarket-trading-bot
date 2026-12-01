"""Claude usage cap + PMBOT_WEB_BACKEND=claude. No network."""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone

import pytest

from orchestrator import claude_budget, config, evidence, judge_model
from orchestrator.llm import routing, usage
from tests.orchestrator.test_judge_model_ab import IDS, SONNET, _market


@pytest.fixture(autouse=True)
def _vault(monkeypatch, tmp_path):
    monkeypatch.setenv("PMBOT_VAULT_PATH", str(tmp_path))
    monkeypatch.setattr(usage, "usage_path", lambda vault_base=None: tmp_path / "llm_usage.jsonl")
    for k in ("PMBOT_JUDGE_MODEL_AB", "PMBOT_JUDGE_MODEL_ALT", "PMBOT_JUDGE_MODEL_ALT_SHARE",
              "PMBOT_JUDGE_MODEL_SONNET", "PMBOT_JUDGE_MODEL_SONNET_SHARE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv(config.RUNNER_MODE_ENV, "live")
    claude_budget.reset()
    return tmp_path


def _write(tmp_path, rows):
    now = datetime.now(timezone.utc)
    with (tmp_path / "llm_usage.jsonl").open("a") as fh:
        for provider, hours_ago, cost in rows:
            row = {"ts": (now - timedelta(hours=hours_ago)).isoformat(), "provider": provider, "role": "x",
                   "cost_usd": 0.0, "notional_cost_usd": cost}
            fh.write(json.dumps(row) + "\n")


def test_sums_only_claude_code_rows_inside_windows(tmp_path):
    _write(tmp_path, [("claude_code", 1, 2.0), ("claude_code", 30, 3.0), ("claude_code", 24 * 8, 100.0),
                      ("openrouter", 1, 50.0)])
    week, day = claude_budget.spent()
    assert week == pytest.approx(5.0) and day == pytest.approx(2.0)


def test_incremental_read_sees_new_rows(tmp_path):
    assert claude_budget.spent() == (0.0, 0.0)
    _write(tmp_path, [("claude_code", 0, 1.5)])
    assert claude_budget.spent()[1] == pytest.approx(1.5)
    _write(tmp_path, [("claude_code", 0, 1.0)])
    assert claude_budget.spent()[1] == pytest.approx(2.5)


def test_budget_env_overrides_and_thresholds(tmp_path, monkeypatch):
    assert (config.claude_weekly_budget_usd(), config.claude_daily_budget_usd()) == (35.0, 10.0)
    _write(tmp_path, [("claude_code", 1, 9.0)])
    assert not claude_budget.over_budget()
    monkeypatch.setenv("PMBOT_CLAUDE_DAILY_BUDGET_USD", "9")
    assert claude_budget.over_budget()  # daily reached
    monkeypatch.delenv("PMBOT_CLAUDE_DAILY_BUDGET_USD")
    monkeypatch.setenv("PMBOT_CLAUDE_WEEKLY_BUDGET_USD", "8")
    assert claude_budget.over_budget()  # weekly reached


def _runner(seen):
    def run(role, payload):
        seen.append((routing._overrides.get() or {}).get(role))
        q = payload["queries"][0]
        return {"results": [{"query": q, "research_data": "- fact | https://example.com/a | 2026-01-01", "error": None}]}
    return run


def test_claude_backend_routes_all_markets_to_sonnet(monkeypatch):
    monkeypatch.setenv("PMBOT_WEB_BACKEND", "claude")
    assert config.web_backend() == "claude"
    for arm in ("primary", "deepseek", "sonnet"):
        seen: list = []
        evidence.fetch_web_rows(_runner(seen), _market(arm), ["q1", "q2"], "2026-01-01")
        assert len(seen) == 2 and all(s and s["model"] == SONNET for s in seen)


def test_claude_backend_is_explicit_only_and_live_only(monkeypatch):
    monkeypatch.setenv("FIRECRAWL_API_KEY", "k")
    assert config.web_backend() == "firecrawl"
    monkeypatch.setenv("PMBOT_WEB_BACKEND", "claude")
    monkeypatch.setenv(config.RUNNER_MODE_ENV, "stub")
    assert config.web_backend() == "gemini"


def test_over_budget_claude_backend_goes_to_gemini(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("PMBOT_WEB_BACKEND", "claude")
    _write(tmp_path, [("claude_code", 1, 36.0)])  # weekly reached
    seen: list = []
    with caplog.at_level("WARNING"):
        rows = evidence.fetch_web_rows(_runner(seen), _market("primary"), ["q1"], "2026-01-01")
    assert seen == [None] and len(rows) == 1
    assert "[CLAUDE-BUDGET]" in caplog.text and "-> gemini" in caplog.text


def test_daily_budget_also_blocks(tmp_path, monkeypatch):
    monkeypatch.setenv("PMBOT_WEB_BACKEND", "claude")
    _write(tmp_path, [("claude_code", 0.5, 10.0)])
    seen: list = []
    evidence.fetch_web_rows(_runner(seen), _market("primary"), ["q1"], "2026-01-01")
    assert seen == [None]


def test_stops_mid_tick_when_crossed(tmp_path, monkeypatch):
    monkeypatch.setenv("PMBOT_WEB_BACKEND", "claude")
    seen: list = []
    evidence.fetch_web_rows(_runner(seen), _market("primary"), ["q1"], "2026-01-01")
    _write(tmp_path, [("claude_code", 0, 40.0)])
    evidence.fetch_web_rows(_runner(seen), _market("primary"), ["q1"], "2026-01-01")
    assert seen[0] and seen[1] is None


def test_sonnet_arm_becomes_primary_when_over_budget_and_is_flagged(tmp_path):
    candidates = [i for i in IDS if evidence.judge_model_arm(i) == "sonnet"]
    assert candidates
    claude_budget.reset()
    sn = candidates[0]
    assert evidence.judge_model_arm(sn) == "sonnet" and "judge_budget_capped" not in judge_model.ledger_fields(sn)
    _write(tmp_path, [("claude_code", 1, 11.0)])
    judge_model.reset_web(sn)  # new evidence build re-checks
    assert evidence.judge_model_arm(sn) == "primary"
    assert judge_model.ledger_fields(sn)["judge_model_arm"] == "primary"
    assert judge_model.ledger_fields(sn)["judge_budget_capped"] is True


def test_under_budget_normal(tmp_path):
    _write(tmp_path, [("claude_code", 1, 1.0)])
    sn = _market("sonnet")
    assert evidence.judge_model_arm(sn) == "sonnet"
    seen: list = []
    evidence.fetch_web_rows(_runner(seen), sn, ["q1"], "2026-01-01")
    assert seen[0] and seen[0]["model"] == SONNET
