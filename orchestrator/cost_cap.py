"""Monthly LLM cost cap for the research budgets (``PMBOT_MONTHLY_COST_CAP_USD``).

The Overseer may tune ``quick_research_budget`` / ``full_research_budget`` (knobs), but spending
stays under the owner's control:

* no cap set: a knob value can only lower the budget, never raise it above the env default;
* cap set and the month's projected spend (month to date / day of month * days in month) is over
  it: the lower of the knob and the env default is used;
* otherwise: the knob value.

``llm_usage.jsonl`` rows with ``cost_usd`` null (no price in ``config/prices.yaml``) count as 0
and are counted separately (``price_missing_count``).
"""
from __future__ import annotations

import calendar
import json
import logging
from datetime import datetime, timezone
from typing import Any, Literal

from orchestrator import config, knobs

log = logging.getLogger(__name__)

_KNOB = {"quick": "quick_research_budget", "full": "full_research_budget"}
_ENV_DEFAULT = {"quick": config.quick_research_budget, "full": config.full_research_budget}


def _month_rows(vault: Any, now: datetime) -> list[dict[str, Any]]:
    path = vault._dirs["ledger"] / "llm_usage.jsonl"
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
            ts = datetime.fromisoformat(str(row["ts"]))
        except (ValueError, KeyError, TypeError):
            continue
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        ts = ts.astimezone(timezone.utc)
        if isinstance(row, dict) and (ts.year, ts.month) == (now.year, now.month):
            out.append(row)
    return out


def month_to_date_usd(vault: Any, now: datetime) -> float:
    """Sum of ``cost_usd`` of the UTC month of ``now`` (null costs count 0)."""
    return float(sum(r.get("cost_usd") or 0.0 for r in _month_rows(vault, now)))


def price_missing_count(vault: Any, now: datetime) -> int:
    """Rows of the month whose cost is unknown (no price configured)."""
    return sum(1 for r in _month_rows(vault, now) if r.get("cost_usd") is None)


def effective_budget(name: Literal["quick", "full"], vault: Any, now: datetime) -> int:
    """Research budget for this tick, see the module docstring; logs one INFO line with the reason."""
    env_default = int(_ENV_DEFAULT[name]())
    value = int(knobs.get(_KNOB[name]))
    cap = config.monthly_cost_cap_usd()
    if cap is None:
        used = min(value, env_default)
        why = "no monthly cap: knob may only lower the env budget"
    else:
        mtd = month_to_date_usd(vault, now)
        dim = calendar.monthrange(now.year, now.month)[1]
        projected = mtd / max(now.day, 1) * dim
        if projected > cap:
            used, why = min(value, env_default), f"projected ${projected:.2f} over cap ${cap:.2f}: lower of knob and env budget"
        else:
            used, why = value, f"projected ${projected:.2f} within cap ${cap:.2f}: knob budget"
    log.info("[BUDGET] %s research budget %d (knob %d, env %d): %s", name, used, value, env_default, why)
    return used
