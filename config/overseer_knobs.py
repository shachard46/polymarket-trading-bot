"""Overseer settings registry: every setting the Overseer may tune, with owner-set limits.

One row per setting: default (today's value), allowed min-max and the biggest change per
directives version (``max_step_abs`` absolute, else ``max_step_frac`` of the current value).
Owner-only settings (sizing, caps, approval flags, the guard constants themselves) are
deliberately absent. Defaults of the D group come from env getters in ``orchestrator.config``
and are read at call time (``knob_defaults()``), so an explicit env value stays the default.

This module imports nothing from ``config.trading_constants`` (that module imports ``BOUNDS``
from here), so defaults that mirror a constant are written out and a test pins them equal.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Literal

BOUND_MAX_STEP_FRAC = 0.15  # a "frac" knob may move at most 15% of its current value per version

# Same names as orchestrator.categories.CATEGORY_GROUPS (a test pins them equal).
_CATEGORY_GROUPS = (
    "elections", "macro_fed", "geopolitics", "crypto", "sports", "culture", "tech_ai", "business", "other",
)


@dataclass(frozen=True)
class Knob:
    name: str
    group: Literal["A", "B", "C", "D", "E"]
    kind: Literal["float", "int"]
    default: float | int
    min: float | int
    max: float | int
    max_step_frac: float | None
    max_step_abs: float | None
    note: str


KNOBS: dict[str, Knob] = {}

# D-group defaults: env getter in orchestrator.config, resolved at call time.
_ENV_DEFAULTS: dict[str, str] = {
    "judge_share_deepseek": "judge_model_alt_share",
    "judge_share_sonnet": "judge_model_sonnet_share",
    "quick_research_budget": "quick_research_budget",
    "full_research_budget": "full_research_budget",
}


def _add(name, group, default, lo, hi, *, abs_=None, frac=None, note=""):
    kind = "int" if isinstance(default, int) and not isinstance(default, bool) else "float"
    if (abs_ is None) == (frac is None):
        raise ValueError(f"knob {name}: exactly one of abs_/frac")
    KNOBS[name] = Knob(name, group, kind, default, lo, hi, frac, abs_, note)


# --- A: which markets we look at --------------------------------------------------------------
_add("queue_weight_soon", "A", 1.0, 0.0, 1.0, abs_=0.25, note="queue order: weight of soonest resolution")
_add("queue_weight_quiet", "A", 0.0, 0.0, 1.0, abs_=0.25, note="queue order: weight of quiet markets")
_add("queue_weight_size", "A", 0.0, 0.0, 1.0, abs_=0.25, note="queue order: weight of market size")
for _g in _CATEGORY_GROUPS:
    _add(f"category_weight_{_g}", "A", 1.0, 0.25, 2.0, abs_=0.25, note=f"queue weight of category {_g}")
_add("concentrated_top1_supply", "A", 0.25, 0.15, 0.50, abs_=0.05, note="top holder share of supply that rejects")
_add("concentrated_top3_supply", "A", 0.50, 0.35, 0.80, abs_=0.05, note="top-3 holder share of supply that rejects")
_add("suspicious_move", "A", 0.15, 0.10, 0.30, abs_=0.03, note="one-day move on thin volume that rejects")
_add("wide_spread_max", "A", 0.08, 0.04, 0.15, abs_=0.02, note="bid-ask spread above this rejects")
_add("ramp_thin_move", "A", 0.25, 0.15, 0.40, abs_=0.05, note="30-day move on thin volume that rejects")
_add("wallet_dominated_top1", "A", 0.60, 0.40, 0.85, abs_=0.05, note="top wallet share of volume that rejects")
_add("gate_min_q", "A", 0.05, 0.03, 0.15, frac=BOUND_MAX_STEP_FRAC, note="price below this is too extreme")
_add("gate_max_q", "A", 0.95, 0.85, 0.97, frac=BOUND_MAX_STEP_FRAC, note="price above this is too extreme")
_add("min_days_to_resolution", "A", 7, 3, 21, frac=BOUND_MAX_STEP_FRAC, note="skip markets resolving sooner")
_add("max_days_to_resolution", "A", 60, 30, 120, frac=BOUND_MAX_STEP_FRAC, note="skip markets resolving later")
_add("max_gate_fails", "A", 6, 3, 12, abs_=1, note="consecutive gate fails before a market retires")
_add("triage_recheck_days", "A", 0, 0, 90, abs_=30, note="re-triage after this many days (0 = never)")
# --- B: when to trust a disagreement -----------------------------------------------------------
_add("research_max_quick_width", "B", 0.20, 0.15, 0.45, frac=BOUND_MAX_STEP_FRAC, note="quick range wider than this escalates")
_add("research_max_sample_spread", "B", 0.15, 0.08, 0.25, frac=BOUND_MAX_STEP_FRAC, note="judge framing gap above this skips")
_add("research_max_q_gap", "B", 0.40, 0.20, 0.45, frac=BOUND_MAX_STEP_FRAC, note="gap to price above this is a misread")
_add("extreme_q_band", "B", 0.15, 0.05, 0.25, abs_=0.05, note="price within this of 0 or 1 counts as extreme")
_add("extreme_max_gap", "B", 0.40, 0.10, 0.45, abs_=0.05, note="largest gap allowed at an extreme price")
_add("research_thin_evidence_max_gap", "B", 0.15, 0.08, 0.30, abs_=0.03, note="gap allowed when evidence is thin")
_add("conf_low_spread", "B", 0.10, 0.06, 0.15, abs_=0.02, note="judge spread above this is low confidence")
_add("conf_low_official_share", "B", 0.20, 0.10, 0.35, abs_=0.05, note="official+major source share below this is low")
_add("conf_high_official_share", "B", 0.40, 0.30, 0.60, abs_=0.05, note="official+major share needed for high")
_add("conf_high_spread", "B", 0.05, 0.03, 0.08, abs_=0.01, note="judge spread needed for high")
_add("conf_high_max_unanswered", "B", 1, 0, 3, abs_=1, note="unanswered cruxes allowed for high")
# --- C: research depth -------------------------------------------------------------------------
_add("crux_count_full_max", "C", 8, 6, 10, abs_=1, note="most questions in a full research")
_add("research_max_web_calls", "C", 12, 8, 20, abs_=2, note="search calls per market")
_add("gap_max_queries", "C", 3, 1, 5, abs_=1, note="follow-up queries in the gap round")
_add("research_min_ttl_hours", "C", 48, 24, 168, abs_=24, note="shortest time before re-research")
_add("research_refresh_price_move", "C", 0.08, 0.04, 0.15, abs_=0.02, note="price move that triggers re-research")
_add("evidence_stale_days", "C", 180, 14, 365, frac=0.5, note="evidence older than this is tagged stale")
# --- D: models and spending --------------------------------------------------------------------
_add("judge_share_deepseek", "D", 0.6, 0.2, 0.8, abs_=0.1, note="share of markets judged by the alt model")
_add("judge_share_sonnet", "D", 0.3, 0.0, 0.5, abs_=0.1, note="share of markets judged by the sonnet arm")
_add("quick_research_budget", "D", 8, 4, 24, abs_=2, note="quick research passes per tick")
_add("full_research_budget", "D", 3, 1, 12, abs_=1, note="full researches per tick")
_add("shadow_rate", "D", 0.10, 0.05, 0.30, abs_=0.05, note="share of quick skips also run in full")
_add("triage_shadow_rate", "D", 0.10, 0.05, 0.30, abs_=0.05, note="share of triage rejects also estimated")
# --- E: price watch ----------------------------------------------------------------------------
_add("price_watch_big_move", "E", 0.15, 0.08, 0.30, abs_=0.03, note="price move that counts as big")

# The original seven knobs (the seed directives file writes only these).
LEGACY_KNOBS = (
    "gate_min_q", "gate_max_q", "min_days_to_resolution", "max_days_to_resolution",
    "research_max_quick_width", "research_max_sample_spread", "research_max_q_gap",
)

# Back-compat shape: name -> {min, max, max_step_frac, ...}. max_step_frac is None for abs-step knobs.
BOUNDS: dict[str, dict[str, Any]] = {
    k: {
        "min": kn.min, "max": kn.max, "max_step_frac": kn.max_step_frac, "max_step_abs": kn.max_step_abs,
        "kind": kn.kind, "group": kn.group, "note": kn.note,
    }
    for k, kn in KNOBS.items()
}


def knob_defaults() -> dict[str, float | int]:
    """Default of every knob; D-group values come from the env getters at call time."""
    from orchestrator import config as _cfg  # noqa: PLC0415

    out: dict[str, float | int] = {}
    for k, kn in KNOBS.items():
        getter = _ENV_DEFAULTS.get(k)
        out[k] = getattr(_cfg, getter)() if getter else kn.default
    return out


def _rule_judge_shares(v: dict) -> str | None:
    if v["judge_share_deepseek"] + v["judge_share_sonnet"] > 1.0 + 1e-9:
        return "judge_share_deepseek + judge_share_sonnet must be at most 1"
    return None


def _rule_q_band(v: dict) -> str | None:
    return None if v["gate_min_q"] < v["gate_max_q"] else "gate_min_q must be below gate_max_q"


def _rule_days(v: dict) -> str | None:
    if v["min_days_to_resolution"] < v["max_days_to_resolution"]:
        return None
    return "min_days_to_resolution must be below max_days_to_resolution"


def _rule_conf_spread(v: dict) -> str | None:
    return None if v["conf_high_spread"] <= v["conf_low_spread"] else "conf_high_spread must be <= conf_low_spread"


def _rule_conf_share(v: dict) -> str | None:
    if v["conf_low_official_share"] <= v["conf_high_official_share"]:
        return None
    return "conf_low_official_share must be <= conf_high_official_share"


def _rule_queue(v: dict) -> str | None:
    if v["queue_weight_soon"] + v["queue_weight_quiet"] + v["queue_weight_size"] > 0:
        return None
    return "the three queue weights cannot all be 0"


CROSS_KNOB_RULES: list[Callable[[dict], str | None]] = [
    _rule_judge_shares, _rule_q_band, _rule_days, _rule_conf_spread, _rule_conf_share, _rule_queue,
]
