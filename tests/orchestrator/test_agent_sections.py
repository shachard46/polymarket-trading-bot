"""Stage 3 task 9: per-agent directive sections (`## Agent: <name>`) and the `agent_directive` payload field."""

from __future__ import annotations

from typing import Any

import pytest

from config.trading_constants import AGENT_SECTION_MAX_CHARS, AGENT_SECTIONS
from orchestrator import evidence
from orchestrator.directives import (
    DirectiveBoundsError,
    agent_directive_for,
    agent_sections,
    render_directives,
    validate_directive_text,
)
from orchestrator.phases import p3_research
from orchestrator.phases.common import _dr_payload
from tests.orchestrator.test_crux_pipeline import ROW, TODAY, Fx

ARCH = "Prefer comparator questions that name a base-rate source."


def _with_sections(vault, **sections: str) -> str:
    return render_directives(vault.read_directives(), filters={}, agent_sections=sections)


def _install(vault, text: str) -> None:
    vault._install_directives(text, 99)


@pytest.fixture()
def fx(monkeypatch, vault):
    return Fx(monkeypatch, vault)


def test_old_file_all_null(vault):
    text = vault.read_directives()
    assert agent_sections(text) == {}
    for agent in ("architect", "gap_analyzer", "web_search", "judge", "post_mortem"):
        assert agent_directive_for(agent, "m1", text) == (None, None)
    assert _dr_payload(ROW, text, [], mode="judge", today=TODAY)["agent_directive"] is None


def test_section_roundtrip_and_mapping(vault):
    text = _with_sections(vault, architect=ARCH)
    assert agent_sections(text) == {"architect": ARCH}
    assert agent_directive_for("architect", "m1", text) == (ARCH, None)
    assert agent_directive_for("judge", "m1", text) == (None, None)
    assert AGENT_SECTIONS["web_search"] == ["web_searcher", "web_extractor"]
    validate_directive_text(vault.read_directives(), text)


def test_section_reaches_only_its_roles(fx):
    _install(fx.vault, _with_sections(
        fx.vault, architect="A-dir", gap_analyzer="G-dir", web_search="W-dir", judge="J-dir"))
    directives = fx.vault.read_directives()
    p3_research.build_evidence(fx.vault, fx.runner, ROW, TODAY, "full")
    meta = fx.vault.read_research_bundle_meta("m1")["crux_meta"]
    p3_research.run_judges(fx.vault, fx.runner, ROW, directives, TODAY, meta)
    assert {p["agent_directive"] for p in fx.of("briefer")} == {"A-dir"}
    assert {p["agent_directive"] for p in fx.of("gap_analyzer")} == {"G-dir"}
    assert {p["agent_directive"] for p in fx.of("deep_researcher")} == {"J-dir"}
    for role in ("scout", "auditor", "source_classifier"):
        for p in fx.of(role):
            assert "agent_directive" not in p


def test_web_roles_get_web_section(vault, monkeypatch):
    _install(vault, _with_sections(vault, web_search="W-dir"))
    seen: list[tuple[str, Any]] = []

    def inner(role, payload):
        seen.append((role, payload.get("agent_directive", "MISSING")))
        return {}

    def fake_fetch_rows(v, market_id, queries, runner, today, source, *a):
        runner("web_searcher", {"market_id": market_id})
        runner("web_extractor", {"market_id": market_id})
        runner("triage", {"market_id": market_id})
        return [], source, False

    monkeypatch.setattr(p3_research, "fetch_rows", fake_fetch_rows)
    fetch, _ = p3_research.make_fetch(vault, inner, "m1", TODAY)
    fetch(["q"])
    assert seen == [("web_searcher", "W-dir"), ("web_extractor", "W-dir"), ("triage", "MISSING")]


def test_web_payload_builders_default_null(monkeypatch):
    seen: list[tuple[str, dict]] = []
    monkeypatch.setattr(evidence, "_agent_rows", lambda runner, role, payload, mid, qs: seen.append((role, payload)) or [
        {"query": q, "research_data": "NOT_FOUND", "error": None} for q in qs])
    monkeypatch.setattr(evidence, "_record_filter", lambda *a, **k: None)
    evidence._fetch_web_rows_once(lambda r, p: {}, "m1", ["q"], TODAY)
    assert seen[0][0] == "web_searcher" and seen[0][1]["agent_directive"] is None


def test_quick_gets_null(vault):
    text = _with_sections(vault, judge="J-dir")
    assert _dr_payload(ROW, text, [], mode="judge", today=TODAY)["agent_directive"] == "J-dir"
    for mode in ("quick", "full"):
        assert _dr_payload(ROW, text, [], mode=mode, today=TODAY)["agent_directive"] is None


def test_post_mortem_payload(vault, monkeypatch):
    from orchestrator.phases import p5_resolution

    monkeypatch.setattr(vault, "read_post_mortem", lambda mid: "")
    monkeypatch.setattr(vault, "read_trade_log", lambda mid: "")
    _install(vault, _with_sections(vault, post_mortem="PM-dir"))
    payload = p5_resolution._post_mortem_payload(vault, "m1", {"outcome_yes": 1})
    assert payload["agent_directive"] == "PM-dir"


def test_unknown_agent_rejected(vault):
    with pytest.raises(DirectiveBoundsError, match="unknown agent"):
        validate_directive_text(vault.read_directives(), _with_sections(vault, scout="hi"))


def test_sizing_words_rejected(vault):
    for bad in ("Use a bigger Kelly fraction", "raise the stake here", "bet size matters", "position size up", "bankroll"):
        with pytest.raises(DirectiveBoundsError, match="forbidden"):
            validate_directive_text(vault.read_directives(), _with_sections(vault, judge=bad))


def test_price_talk_rejected(vault):
    for bad in ("Look at the market price", "check the odds", "see polymarket", "go to https://x.io"):
        with pytest.raises(DirectiveBoundsError, match="forbidden"):
            validate_directive_text(vault.read_directives(), _with_sections(vault, judge=bad))


def test_length_cap(vault):
    ok = "a" * AGENT_SECTION_MAX_CHARS
    validate_directive_text(vault.read_directives(), _with_sections(vault, judge=ok))
    with pytest.raises(DirectiveBoundsError, match="chars"):
        validate_directive_text(vault.read_directives(), _with_sections(vault, judge=ok + "b"))


def test_no_similarity_check_from_empty(vault):
    validate_directive_text(vault.read_directives(), _with_sections(vault, judge="x" * 1000))
