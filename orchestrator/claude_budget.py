"""Usage cap on the bot's Claude-subscription (``claude_code``) spend, so it stays well under the owner's weekly plan.

Spend = sum of ``notional_cost_usd`` of ``claude_code`` rows in ``Vault/05_Ledger/llm_usage.jsonl`` over a rolling 7 days and
a rolling 24 hours. When either reaches its budget (``CLAUDE_WEEKLY_BUDGET_USD`` / ``CLAUDE_DAILY_BUDGET_USD``, env
overrides ``PMBOT_CLAUDE_WEEKLY_BUDGET_USD`` / ``PMBOT_CLAUDE_DAILY_BUDGET_USD``) :func:`over_budget` is True: claude web
queries go to the gemini web_searcher and the sonnet judge arm is not used (the market takes ``primary``).

The ledger is read incrementally (only bytes appended since the last check), so a check before every call is cheap.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

from orchestrator import config

log = logging.getLogger(__name__)

PROVIDER = "claude_code"
WEEK_SEC = 7 * 86400
DAY_SEC = 86400
LOG_EVERY_SEC = 300.0  # the [CLAUDE-BUDGET] line is throttled to about once per tick

_lock = threading.Lock()
_rows: deque[tuple[float, float]] = deque()  # (epoch ts, notional usd) of claude_code rows inside the 7d window
_state: dict[str, object] = {"path": None, "offset": 0, "partial": b""}
PIN_TTL_SEC = 900.0
_pins: dict[str, tuple[bool, float]] = {}  # market_id -> (sonnet arm allowed, monotonic ts), fixed from the evidence build to its judges
_last_log: dict[str, float] = {}


def reset() -> None:
    """Forget the cached ledger read, market pins and log throttle (tests; a new vault)."""
    with _lock:
        _rows.clear()
        _state.update(path=None, offset=0, partial=b"")
        _pins.clear()
        _last_log.clear()


def _parse(line: bytes) -> tuple[float, float] | None:
    if b"claude_code" not in line:
        return None
    try:
        row = json.loads(line)
        if row.get("provider") != PROVIDER:
            return None
        cost = float(row.get("notional_cost_usd") or 0.0)
        ts = datetime.fromisoformat(str(row["ts"]))
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.timestamp(), cost


def _path() -> Path:
    from orchestrator.llm import usage  # noqa: PLC0415

    return usage.usage_path()


def _refresh(now: float) -> None:
    path = _path()
    try:
        size = path.stat().st_size
    except OSError:
        _rows.clear()
        _state.update(path=str(path), offset=0, partial=b"")
        return
    if _state["path"] != str(path) or size < int(_state["offset"]):  # other vault or truncated file: reload
        _rows.clear()
        _state.update(path=str(path), offset=0, partial=b"")
    if size > int(_state["offset"]):
        with path.open("rb") as fh:
            fh.seek(int(_state["offset"]))
            data = bytes(_state["partial"]) + fh.read(size - int(_state["offset"]))
        _state["offset"] = size
        *lines, tail = data.split(b"\n")  # tail = unfinished last line (empty when the chunk ends in a newline)
        _state["partial"] = tail
        for line in lines:
            parsed = _parse(line)
            if parsed is not None:
                _rows.append(parsed)
        _rows_sorted = sorted(_rows)
        _rows.clear()
        _rows.extend(_rows_sorted)
    while _rows and _rows[0][0] < now - WEEK_SEC:
        _rows.popleft()


def spent(now: float | None = None) -> tuple[float, float]:
    """(spent_7d, spent_24h) of claude_code ``notional_cost_usd`` over the rolling windows."""
    t = time.time() if now is None else now
    with _lock:
        _refresh(t)
        week = sum(c for ts, c in _rows if ts >= t - WEEK_SEC)
        day = sum(c for ts, c in _rows if ts >= t - DAY_SEC)
    return week, day


def over_budget(now: float | None = None) -> bool:
    """True when the weekly or the daily budget is reached."""
    week, day = spent(now)
    return week >= config.claude_weekly_budget_usd() or day >= config.claude_daily_budget_usd()


def log_capped(target: str, now: float | None = None) -> None:
    """INFO-log (throttled) that claude usage is over budget and where the traffic goes instead."""
    t = time.monotonic()
    if t - _last_log.get(target, -LOG_EVERY_SEC) < LOG_EVERY_SEC:
        return
    _last_log[target] = t
    week, day = spent(now)
    log.warning(
        "[CLAUDE-BUDGET] spent_7d=$%.2f/$%.2f spent_24h=$%.2f/$%.2f -> %s",
        week, config.claude_weekly_budget_usd(), day, config.claude_daily_budget_usd(), target,
    )


def sonnet_arm_allowed(market_id: str) -> bool:
    """Whether a market of the sonnet band may use the sonnet arm. Decided once per evidence build (see :func:`release`)."""
    key = str(market_id)
    with _lock:
        pinned = _pins.get(key)
    if pinned is not None and time.monotonic() - pinned[1] < PIN_TTL_SEC:
        return pinned[0]
    allowed = not over_budget()
    with _lock:
        _pins[key] = (allowed, time.monotonic())
    if not allowed:
        log_capped("primary judge (sonnet arm off)")
    return allowed


def capped(market_id: str) -> bool:
    """True when this market's sonnet-band draw was demoted to primary by the budget."""
    with _lock:
        pin = _pins.get(str(market_id))
    return pin is not None and not pin[0]


def release(market_id: str) -> None:
    """Start of a new evidence build: the next arm lookup re-checks the budget."""
    with _lock:
        _pins.pop(str(market_id), None)
