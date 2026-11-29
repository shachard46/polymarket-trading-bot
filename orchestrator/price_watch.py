"""Price watch (measure-only): market price at fixed checkpoints after each pipeline decision.

For every (market, scoring group) the latest decision row is the *anchor*. At 1/3/7/14 days after it
and 24 h before the market ends, the YES price is read from CLOB price history and one row is appended
to ``Vault/05_Ledger/price_watch.jsonl`` (separate from ``decisions.jsonl``). Nothing here trades, filters
or changes market status. Row contract: ``docs/blueprints/001-overseer-improvement.stage2-plan.md``.
"""

from __future__ import annotations

import json
import logging
import statistics
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from config.pipeline_eras import era_for_ts
from config.trading_constants import PRICE_WATCH
from orchestrator import knobs
from orchestrator import polymarket_api
from orchestrator.stats.groups import scoring_group
from orchestrator.util import to_float

log = logging.getLogger(__name__)

WATCH_FILE = "price_watch.jsonl"
_FILTER_GROUPS_NO_P = ("triage_reject", "gate_reject")
_YES_TOKEN_CACHE: dict[str, str] = {}


def _utc(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00").replace(" ", "T", 1))
        except (TypeError, ValueError):
            return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _clip(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def _entry_price(row: dict[str, Any]) -> float | None:
    """Price paid for the bought side: ledger ``price`` (allocation price), else the ask."""
    for key in ("price", "ask"):
        v = to_float(row.get(key))
        if v is not None:
            return v
    return None


def anchors(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Latest decision row by ``ts`` per (market, scoring group); bookkeeping/system rows and rows without
    a price or a parsable ``ts`` are ignored. A later row of the same group replaces the earlier anchor."""
    best: dict[tuple[str, str], tuple[datetime, dict[str, Any]]] = {}
    for r in rows:
        mid = r.get("market_id")
        if not mid or mid == "_tick":
            continue
        group = scoring_group(r)
        if group == "system":
            continue
        ts = _utc(r.get("ts"))
        q0 = to_float(r.get("q_research"))
        if q0 is None:
            q0 = to_float(r.get("q"))
        if ts is None or q0 is None:
            continue
        key = (mid, group)
        if key not in best or ts >= best[key][0]:
            best[key] = (ts, r)
    out = []
    for (mid, group), (ts, r) in best.items():
        q0 = to_float(r.get("q_research"))
        if q0 is None:
            q0 = to_float(r.get("q"))
        p = None if group.split(":")[0] in _FILTER_GROUPS_NO_P else to_float(r.get("p"))
        out.append({
            "market_id": mid, "group": group, "ts": ts, "anchor_ts": str(r.get("ts")),
            "q0": q0, "p": p, "end_date": _utc(r.get("end_date")),
            "event_id": r.get("event_id"), "category_group": r.get("category_group"),
            "directive_version": r.get("directive_version"), "code_version": r.get("code_version"),
            "stage": r.get("stage"), "side": r.get("side"),
            "entry": _entry_price(r) if r.get("stage") == "traded" else None,
        })
    return out


def checkpoint_ts(anchor: dict[str, Any], checkpoint: str) -> datetime | None:
    if checkpoint == "pre_end":
        end = anchor.get("end_date")
        if end is None:
            return None
        ts = end - timedelta(hours=PRICE_WATCH["pre_end_hours"])
        return ts if ts > anchor["ts"] else None
    return anchor["ts"] + timedelta(days=int(checkpoint.rstrip("d")))


def all_checkpoints() -> list[str]:
    return [f"{d}d" for d in PRICE_WATCH["checkpoints_days"]] + ["pre_end"]


def due_checkpoints(
    anchor: dict[str, Any], done: set[tuple[Any, ...]], now: datetime,
) -> list[str]:
    """Checkpoints already in the past and not yet written. Once ``pre_end`` is written the watch is over;
    day checkpoints after ``pre_end`` are not watched (prices then move on the result itself)."""
    key = (anchor["market_id"], anchor["group"], anchor["anchor_ts"])
    if (*key, "pre_end") in done:
        return []
    pre_end = checkpoint_ts(anchor, "pre_end")
    out = []
    for cp in all_checkpoints():
        if (*key, cp) in done:
            continue
        cts = checkpoint_ts(anchor, cp)
        if cts is None or cts > now:
            continue
        if cp != "pre_end" and pre_end is not None and cts > pre_end:
            continue
        out.append(cp)
    return out


def _price_at(path: list[tuple[int, float]], ts: datetime) -> tuple[float, float] | None:
    """``(price, age_hours)`` of the last point at or before ``ts``, at most ``max_point_age_hours`` older; else None.
    No trade means the price is unchanged, so an old point is still valid."""
    t = ts.timestamp()
    best = None
    for pt, pp in path:
        if pt <= t and (best is None or pt >= best[0]):
            best = (pt, pp)
    if best is None or t - best[0] > PRICE_WATCH["max_point_age_hours"] * 3600:
        return None
    return best[1], (t - best[0]) / 3600.0


def _daily_std(path: list[tuple[int, float]], anchor_ts: datetime) -> float | None:
    """Std of day-to-day price changes (last point per UTC day) over the lookback before the anchor."""
    lo = anchor_ts - timedelta(days=PRICE_WATCH["noisy_lookback_days"])
    last_by_day: dict[Any, float] = {}
    for t, p in sorted(path):
        dt = datetime.fromtimestamp(t, tz=timezone.utc)
        if lo <= dt <= anchor_ts:
            last_by_day[dt.date()] = p
    days = sorted(last_by_day)
    diffs = [last_by_day[b] - last_by_day[a] for a, b in zip(days, days[1:])]
    if len(diffs) < 2:
        return None
    return statistics.pstdev(diffs)


def _era(ts: str) -> str:
    try:
        return era_for_ts(ts)
    except (TypeError, ValueError):
        return "unknown"


def checkpoint_row(
    anchor: dict[str, Any], path: list[tuple[int, float]], checkpoint: str, now: datetime | None = None,
) -> dict[str, Any] | None:
    """The ledger row for one checkpoint, or None when the path has no point close enough before it."""
    cts = checkpoint_ts(anchor, checkpoint)
    if cts is None:
        return None
    found = _price_at(path, cts)
    if found is None:
        return None
    q_t, age_h = found
    q0, p = anchor["q0"], anchor["p"]
    move = q_t - q0
    toward = gap_closed = None
    if p is not None and abs(p - q0) >= PRICE_WATCH["min_direction_gap"]:
        toward = move * (1.0 if p > q0 else -1.0)
        gap_closed = _clip(move / (p - q0), -2.0, 2.0)
    a_ts, c_t = anchor["ts"].timestamp(), cts.timestamp()
    window = [pp for pt, pp in path if a_ts <= pt <= c_t]
    max_abs = max([abs(x - q0) for x in window] + [abs(move)])
    entry = clv = None
    if anchor.get("stage") == "traded" and anchor.get("entry") is not None:
        entry = anchor["entry"]
        side_now = (1.0 - q_t) if str(anchor.get("side")).upper() == "NO" else q_t
        clv = side_now - entry
    std = _daily_std(path, anchor["ts"])
    return {
        "market_id": anchor["market_id"], "event_id": anchor["event_id"],
        "category_group": anchor["category_group"], "group": anchor["group"],
        "era": _era(anchor["anchor_ts"]), "directive_version": anchor["directive_version"],
        "code_version": anchor["code_version"], "anchor_ts": anchor["anchor_ts"], "q0": q0, "p": p,
        "checkpoint": checkpoint, "checkpoint_ts": cts.isoformat(), "q_t": q_t,
        "point_age_hours": age_h, "missing": False,
        "move": move, "toward": toward, "gap_closed": gap_closed,
        "max_abs_move": max_abs, "big_move": max_abs >= knobs.get("price_watch_big_move"),
        "entry": entry, "clv": clv, "daily_std": std,
        "noisy": None if std is None else std > PRICE_WATCH["noisy_daily_std"],
        "ts": (now or datetime.now(timezone.utc)).isoformat(),
    }


def missing_row(anchor: dict[str, Any], checkpoint: str, now: datetime) -> dict[str, Any]:
    """Terminal row: no usable price for this checkpoint. Written once so it is never fetched again."""
    cts = checkpoint_ts(anchor, checkpoint)
    return {
        "market_id": anchor["market_id"], "event_id": anchor["event_id"],
        "category_group": anchor["category_group"], "group": anchor["group"],
        "era": _era(anchor["anchor_ts"]), "directive_version": anchor["directive_version"],
        "code_version": anchor["code_version"], "anchor_ts": anchor["anchor_ts"],
        "q0": anchor["q0"], "p": anchor["p"], "checkpoint": checkpoint,
        "checkpoint_ts": cts.isoformat() if cts else None, "q_t": None, "point_age_hours": None,
        "missing": True, "move": None, "toward": None, "gap_closed": None, "max_abs_move": None,
        "big_move": None, "entry": anchor.get("entry"), "clv": None, "daily_std": None, "noisy": None,
        "ts": now.isoformat(),
    }


FAILURES_FILE = "price_watch_failures.json"


def _load_failures(vault: Any) -> dict[str, int]:
    try:
        data = json.loads((watch_path(vault).with_name(FAILURES_FILE)).read_text(encoding="utf-8"))
        return {str(k): int(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _save_failures(vault: Any, counts: dict[str, int]) -> None:
    try:
        path = watch_path(vault).with_name(FAILURES_FILE)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(counts, sort_keys=True), encoding="utf-8")
    except OSError:
        log.warning("price watch failure counter write failed", exc_info=True)


def watch_path(vault: Any):
    return vault._dirs["ledger"] / WATCH_FILE


def read_watch_rows(vault: Any) -> list[dict[str, Any]]:
    path = watch_path(vault)
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def _yes_token(market_id: str) -> str | None:
    if market_id in _YES_TOKEN_CACHE:
        return _YES_TOKEN_CACHE[market_id]
    row = polymarket_api.fetch_market(market_id)  # YES token chosen by outcome label, never by position
    token = (row or {}).get("yes_token_id")
    if token:
        _YES_TOKEN_CACHE[market_id] = str(token)
        return str(token)
    return None


def _fetch_market_path(market_id: str, start_ts: int) -> list[tuple[int, float]] | None:
    try:
        token = _yes_token(market_id)
        if not token:
            return None
        return polymarket_api.fetch_price_path(token, start_ts)
    except Exception:  # noqa: BLE001 - one market must not stop the others
        log.warning("price watch fetch failed for %s", market_id, exc_info=True)
        return None


def run(vault: Any, now: datetime | None = None, rows: Iterable[dict[str, Any]] | None = None) -> dict[str, int]:
    """One pass: write every due checkpoint row it can. Returns counters; fetch errors are counted, not raised.

    Never-ending retries are avoided with terminal ``missing: true`` rows (``q_t`` null, written once, so the
    checkpoint is never fetched again): (a) the path was fetched but has no point within
    ``max_point_age_hours`` of a checkpoint that is already ``missing_after_hours`` past; (b) the path fetch
    failed ``max_fetch_failures`` ticks in a row for the market (counter in ``price_watch_failures.json``
    next to the ledger file; any success resets it) - then all its due checkpoints get terminal rows."""
    from orchestrator import ledger

    now = now or datetime.now(timezone.utc)
    if rows is None:
        rows = ledger.iter_rows(vault)
    done = {
        (r.get("market_id"), r.get("group"), r.get("anchor_ts"), r.get("checkpoint"))
        for r in read_watch_rows(vault)
    }

    due: dict[str, list[tuple[dict[str, Any], list[str]]]] = {}
    for a in anchors(rows):
        cps = due_checkpoints(a, done, now)
        if cps:
            due.setdefault(a["market_id"], []).append((a, cps))

    def oldest(mid: str) -> datetime:
        return min(checkpoint_ts(a, cps[0]) or now for a, cps in due[mid])

    order = sorted(due, key=oldest)[: PRICE_WATCH["max_fetch_per_tick"]]
    starts = {
        mid: int(min(a["ts"] for a, _ in due[mid]).timestamp()
                 - PRICE_WATCH["noisy_lookback_days"] * 86400)
        for mid in order
    }
    with ThreadPoolExecutor(max_workers=max(1, int(PRICE_WATCH["workers"]))) as pool:
        paths = list(pool.map(lambda m: _fetch_market_path(m, starts[m]), order))

    n_rows = failures = n_missing = 0
    new_lines: list[str] = []
    counts = _load_failures(vault)
    limit = int(PRICE_WATCH["max_fetch_failures"])
    stale = timedelta(hours=PRICE_WATCH["missing_after_hours"])
    for mid, path in zip(order, paths):
        gave_up = False
        if path is None:
            failures += 1
            counts[mid] = counts.get(mid, 0) + 1
            gave_up = counts[mid] >= limit
            if not gave_up:
                continue
        else:
            counts.pop(mid, None)
        for a, cps in due[mid]:
            for cp in cps:
                row = None if gave_up else checkpoint_row(a, path, cp, now)
                if row is None and (gave_up or now - (checkpoint_ts(a, cp) or now) > stale):
                    row = missing_row(a, cp, now)
                    n_missing += 1
                if row is not None:
                    new_lines.append(json.dumps(row, default=str, sort_keys=True))
                    n_rows += 1
        if gave_up:
            counts.pop(mid, None)
    _save_failures(vault, counts)
    if new_lines:
        try:
            p = watch_path(vault)
            p.parent.mkdir(parents=True, exist_ok=True)
            with p.open("a", encoding="utf-8") as fh:
                fh.write("\n".join(new_lines) + "\n")
        except OSError:
            log.exception("price watch write failed")
            n_rows = 0
    stats = {"due": len(due), "fetched": len(order), "rows": n_rows, "failures": failures, "missing": n_missing}
    log.info("[PRICE WATCH] markets due=%d fetched=%d rows written=%d fetch failures=%d missing=%d",
             stats["due"], stats["fetched"], stats["rows"], stats["failures"], stats["missing"])
    return stats
