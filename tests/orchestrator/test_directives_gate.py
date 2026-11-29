"""F3 regression: Overseer output is structurally validated before overwriting directives."""

from __future__ import annotations

from orchestrator.directives import directive_sections

from typing import Any

import pytest

from config.trading_constants import FILTERS
from obsidian_utils import (
    DirectivesPayload,
    ObsidianManager,
)
from orchestrator import phases
from orchestrator.directives import extract_filter_directives

_VALID_DIRECTIVES = """\
---
title: Active Directives
---

# Active Directives

## Research Protocol

Body.

## Filter Weightings

```yaml
filters:
  gate_min_q: 0.05
```

## Risk Constraints

Body.

## Output Requirements

Body.
"""


def test_seed_directives_pass_structural_validation(tmp_path):
    vault = ObsidianManager(vault_base=tmp_path)
    assert vault.cold_start_protocol() is True
    seed = vault.read_directives()
    DirectivesPayload(new_directives_markdown=seed, rationale="seed")


def test_directives_payload_rejects_missing_frontmatter():
    with pytest.raises(Exception):
        DirectivesPayload(
            new_directives_markdown="## Research Protocol\n\nbody",
            rationale="x",
        )


def test_directives_payload_rejects_missing_required_header():
    bad = _VALID_DIRECTIVES.replace("## Risk Constraints", "## Bogus Header")
    with pytest.raises(Exception):
        DirectivesPayload(new_directives_markdown=bad, rationale="x")


def test_directives_payload_accepts_valid_doc():
    DirectivesPayload(new_directives_markdown=_VALID_DIRECTIVES, rationale="ok")


def test_phase6_quarantines_malformed_overseer_output(tmp_path, monkeypatch):
    monkeypatch.setattr("orchestrator.phases.p6_overseer._floor_met", lambda nb, ids: True)
    monkeypatch.setenv("OVERSEER_MIN_NEW_RESOLVED", "0")
    vault = ObsidianManager(vault_base=tmp_path)
    vault.cold_start_protocol()
    seed_before = vault.read_directives()

    def bad_overseer(role: str, payload: dict[str, Any]) -> dict[str, Any]:
        if role == "overseer_investigator":
            return {"investigate": [], "stats_sections": [], "notebook_updates": [], "error": None}
        return {
            "new_directives_markdown": "totally free-form garbage with no frontmatter",
            "rationale": "I felt creative",
            "error": None,
        }

    phases.phase6_macro_learning_loop(vault, runner=bad_overseer)

    # Directives must NOT have been overwritten.
    assert directive_sections(vault.read_directives()) == directive_sections(seed_before)  # (the run is counted in frontmatter)
    assert vault.latest_directives_version() == 1

    # No separate error vault — prior directives are retained in place.
    assert (tmp_path / "Vault" / "05_Errors").exists() is False


def test_phase6_writes_directives_when_valid(tmp_path, monkeypatch):
    monkeypatch.setattr("orchestrator.phases.p6_overseer._floor_met", lambda nb, ids: True)
    monkeypatch.setenv("OVERSEER_MIN_NEW_RESOLVED", "0")
    vault = ObsidianManager(vault_base=tmp_path)
    vault.cold_start_protocol()

    def good_overseer(role: str, payload: dict[str, Any]) -> dict[str, Any]:
        if role == "overseer_investigator":
            return {"investigate": [], "stats_sections": [], "notebook_updates": [], "error": None}
        return {
            "new_directives_markdown": _VALID_DIRECTIVES,
            "rationale": "calibrated",
            "error": None,
        }

    phases.phase6_macro_learning_loop(vault, runner=good_overseer)
    assert "## Research Protocol" in vault.read_directives()
    # the Hub stamps the next version; the Overseer's body is kept verbatim
    assert "version: 2" in vault.read_directives()
    assert "# Active Directives\n\n## Research Protocol\n\nBody." in vault.read_directives()


def test_extract_filter_directives_from_seed(vault):
    directives = vault.read_directives()
    parsed = extract_filter_directives(directives)
    assert parsed["gate_min_q"] == FILTERS["gate_min_q"]
    assert parsed["research_max_quick_width"] == FILTERS["research_max_quick_width"]


def test_extract_filter_directives_fallback_on_empty():
    parsed = extract_filter_directives("")
    assert all(parsed[k] == v for k, v in FILTERS.items())  # FILTERS plus every registry knob at its default


def test_extract_filter_directives_custom_yaml():
    md = """---
version: "0.2"
---

## Filter Weightings

```yaml
filters:
  gate_min_q: 0.07
  research_max_quick_width: 0.2
```

## Risk Constraints

x
"""
    parsed = extract_filter_directives(md)
    assert parsed["gate_min_q"] == 0.07
    assert parsed["research_max_quick_width"] == 0.2
    assert parsed["arbitrage_max_combined_ask"] == FILTERS["arbitrage_max_combined_ask"]


def test_directive_coercion():
    md = (
        "## Filter Weightings\n```yaml\nfilters:\n"
        "  gate_min_q: '0.07'\n  min_days_to_resolution: -5\n"
        "  research_max_q_gap: .inf\n  bogus: 1\n```\n"
    )
    out = extract_filter_directives(md)
    assert out["gate_min_q"] == 0.07
    assert out["min_days_to_resolution"] == FILTERS["min_days_to_resolution"]
    assert out["research_max_q_gap"] == FILTERS["research_max_q_gap"]
