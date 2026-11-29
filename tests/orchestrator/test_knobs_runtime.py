"""Stage 3 task 2: per-tick settings accessor."""
from __future__ import annotations

import pytest

from config.overseer_knobs import knob_defaults
from obsidian_utils import ObsidianManager
from orchestrator import knobs


@pytest.fixture()
def vault(tmp_path):
    v = ObsidianManager(vault_base=tmp_path)
    v.cold_start_protocol()
    return v


def test_get_default_before_refresh():
    assert knobs.get("suspicious_move") == knob_defaults()["suspicious_move"]
    assert knobs.snapshot() == knob_defaults()


def test_refresh_reads_directives(vault):
    text = vault.read_directives()
    assert "```yaml\nfilters:\n" in text
    text = text.replace("```yaml\nfilters:\n", "```yaml\nfilters:\n  suspicious_move: 0.18\n", 1)
    (vault._dirs["system"] / "active_directives.md").write_text(text)
    got = knobs.refresh(vault)
    assert got["suspicious_move"] == 0.18 == knobs.get("suspicious_move")
    assert knobs.snapshot()["suspicious_move"] == 0.18


def test_unknown_knob_raises():
    with pytest.raises(KeyError):
        knobs.get("lambda")


def test_override_restores():
    before = knobs.get("suspicious_move")
    with knobs.override({"suspicious_move": 0.2}):
        assert knobs.get("suspicious_move") == 0.2
    assert knobs.get("suspicious_move") == before
    with pytest.raises(KeyError):
        with knobs.override({"nope": 1}):
            pass


def test_old_directives_no_version_bump(vault):
    v0 = vault.latest_directives_version()
    got = knobs.refresh(vault)
    assert vault.latest_directives_version() == v0
    assert got == knob_defaults()
