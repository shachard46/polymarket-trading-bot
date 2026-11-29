"""Per-tick accessor for the Overseer-tunable settings (``config/overseer_knobs.py``).

``refresh(vault)`` runs once at the start of each pipeline tick and replaces the module-level
snapshot atomically; readers call ``get(name)``. Before any refresh (and in tests) ``get``
returns the registry default, so behaviour only changes once a directives file overrides a value.
Refreshing never writes: it does not touch the directives version.
"""
from __future__ import annotations

import logging
import os
from contextlib import contextmanager
from typing import Any, Iterator

from config.overseer_knobs import KNOBS, knob_defaults

log = logging.getLogger(__name__)

# None = never refreshed: get() then returns live defaults (env-based D defaults stay current).
_values: dict[str, float | int] | None = None


def refresh(vault: Any) -> dict[str, float | int]:
    """Read the live directives and replace the snapshot; return it."""
    global _values
    from orchestrator.directives import effective_knobs  # noqa: PLC0415 - avoids an import cycle

    text = vault.read_directives()
    new = {k: v for k, v in effective_knobs(text).items() if k in KNOBS}
    _log_env_winners(text, new)
    _values = new  # single reference assignment: readers see the old or the new dict, never a mix
    return dict(new)


# D knobs whose default is an env var: when the owner set it explicitly, say which one wins.
_ENV_NAMES = {
    "judge_share_deepseek": "PMBOT_JUDGE_MODEL_ALT_SHARE",
    "judge_share_sonnet": "PMBOT_JUDGE_MODEL_SONNET_SHARE",
    "quick_research_budget": "PMBOT_QUICK_RESEARCH_BUDGET",
    "full_research_budget": "PMBOT_FULL_RESEARCH_BUDGET",
}


def _log_env_winners(text: str, values: dict[str, float | int]) -> None:
    """One INFO line per explicitly set env knob and tick: directive or env wins. An env value outside the
    knob's range is still used while no directive sets the knob (owner's choice), with a WARNING."""
    from orchestrator.directives import parse_filters_block  # noqa: PLC0415

    filters = parse_filters_block(text) or {}
    for name, env in _ENV_NAMES.items():
        if not os.environ.get(env, "").strip():
            continue
        kn = KNOBS[name]
        if filters.get(name) is not None:
            log.info("[KNOBS] %s=%s from a directive overrides %s=%s", name, values[name], env, os.environ[env])
            continue
        log.info("[KNOBS] %s=%s from env %s (no directive sets it)", name, values[name], env)
        if not kn.min <= values[name] <= kn.max:
            log.warning(
                "[KNOBS] %s=%s from env %s is outside the Overseer range [%s, %s]; used as is until a "
                "directive sets it (the Overseer must then stay inside the range)",
                name, values[name], env, kn.min, kn.max,
            )


def get(name: str) -> float | int:
    """Current value of a knob; an unknown name raises ``KeyError``."""
    if name not in KNOBS:
        raise KeyError(f"unknown knob {name!r}")
    snap = _values
    if snap is not None and name in snap:
        return snap[name]
    return knob_defaults()[name]


def snapshot() -> dict[str, float | int]:
    snap = _values
    return dict(snap) if snap is not None else knob_defaults()


def reset() -> None:
    """Forget the snapshot (back to defaults); tests call this between cases."""
    global _values
    _values = None


@contextmanager
def override(values: dict[str, float | int]) -> Iterator[None]:
    """Temporarily replace some knob values (unknown name raises ``KeyError``)."""
    global _values
    unknown = [k for k in values if k not in KNOBS]
    if unknown:
        raise KeyError(f"unknown knob(s) {unknown}")
    saved = _values
    _values = {**snapshot(), **values}
    try:
        yield
    finally:
        _values = saved
