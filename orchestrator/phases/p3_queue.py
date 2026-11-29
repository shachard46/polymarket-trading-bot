"""Phase 3 entrypoints: candidate queue, QUICK scan, parallel FULL stage and the tick budget."""

from __future__ import annotations

import threading
from collections import Counter
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from obsidian_utils import ObsidianManager
from config.trading_constants import (
    MAX_FULL_PER_COUNTRY_PER_TICK,
    MAX_ORDER_USD,
    MAX_FULL_PER_EVENT_PER_TICK,
    SHADOW_MAX_PER_TICK,
    TRIAGE_SHADOW_MAX_PER_TICK,
)
from orchestrator import cost_cap, evidence, gate, judge_model, knobs, scraper
from orchestrator.categories import normalize_category
from orchestrator.config import (
    research_tick_budget_sec,
    research_workers,
    top_qualitative_markets,
)
from orchestrator.directives import extract_filter_directives
from orchestrator.live_prompt import today_date
from orchestrator.phases import p3_full  # module access: tests patch ``p3_full._research_market``
from orchestrator.phases.common import (
    Phase3Candidate,
    Phase3Kind,
    _as_float,
    _carry_filter_signals,
    _open_trade_shows_bet_not_edge_dq,
    _write_filter_state,
    log,
)
from orchestrator.phases.p3_research import potential_max_stake_usd
from orchestrator.phases.p3_quick import _quick_stage, _triage_shadow_payload, _triage_shadow_quick
from orchestrator.phases.research_state import (
    _attempt_cooldown_active,
    _error_free_active_fm,
    _refresh_reason,
)
from orchestrator.runner import AgentRunner, prefetch_runner, spawn_agent
from orchestrator.scraper import market_data_pricing_error
from orchestrator.util import parse_ts
from orchestrator.state import InfraUnavailable, is_inactive, market_quarantine

_SKIP_OUTCOMES = frozenset({
    "no_divergence", "sample_disagreement", "probable_misread", "no_evidence", "compound_inconsistent",
    "thin_evidence_disagreement", "extreme_disagreement",
})


def _clip01(x: float) -> float:
    return max(0.0, min(1.0, x))


def _record_group(record: dict[str, Any]) -> str:
    md = record.get("market_data") if isinstance(record.get("market_data"), dict) else {}
    group = record.get("category_group") or md.get("category_group")
    if group:
        return str(group)
    triage = record.get("triage") if isinstance(record.get("triage"), dict) else {}
    return normalize_category(triage.get("category") or record.get("category") or md.get("category"))


def priority_score(row: dict[str, Any], k: dict[str, Any], now: datetime | None = None) -> float:
    """Queue priority (higher first): category weight * (w_soon*soon + w_quiet*quiet + w_size*size), all in [0, 1]."""
    now = now or datetime.now(timezone.utc)
    md = row.get("market_data") if isinstance(row.get("market_data"), dict) else {}
    end = parse_ts(row.get("end_date")) if row.get("end_date") else None
    soon = 0.0
    if end is not None:
        days = (end - now).total_seconds() / 86400.0
        soon = _clip01(1.0 - days / float(k["max_days_to_resolution"]))
    quiet = _clip01(_as_float(row.get("confidence_multiplier")) or 0.0)
    size = _clip01(potential_max_stake_usd(md) / MAX_ORDER_USD)
    base = k["queue_weight_soon"] * soon + k["queue_weight_quiet"] * quiet + k["queue_weight_size"] * size
    group = _record_group(row)
    weight = k.get(f"category_weight_{group}", k.get("category_weight_other", 1.0))
    return round(float(weight) * base, 9)


def queue_sort_key(
    candidate: Phase3Candidate, k: dict[str, Any], now: datetime | None = None
) -> tuple[bool, float, str, float, str]:
    """Missing end_date last, then priority desc, then end_date, gate score (the old order), market id."""
    ev = candidate.filter_record
    end = ev.get("end_date")
    end = str(end) if end else ""
    cm = _as_float(ev.get("confidence_multiplier")) or 0.0
    return (not end, -priority_score(ev, k, now), end, -cm, candidate.market_id)


def _qualitative_rank_key(candidate: Phase3Candidate) -> tuple[bool, str, float, str]:
    """Soonest resolution first (missing end_date last), then gate score, then market id."""
    ev = candidate.filter_record
    end = ev.get("end_date")
    end = str(end) if end else ""
    try:
        cm = float(ev.get("confidence_multiplier", 0.0))
    except (TypeError, ValueError):
        cm = 0.0
    return (not end, end, -cm, candidate.market_id)


def build_phase3_queue(
    vault: ObsidianManager, now: datetime | None = None, *, apply_cap: bool = True
) -> list[Phase3Candidate]:
    """Scan ``01_Filters/`` for gate+triage survivors (``passed: true``) needing research.

    - ``initial``: no error-free research and no still-valid skip/cooldown from an
      earlier attempt (``research_state``).
    - ``refresh``: error-free research older than its TTL, or flagged by Phase 2
      (``refresh_reason``: price moved > 8 points since ``q_at_research``). Markets
      holding an open bet are never refreshed.

    With ``apply_cap=False`` the full sorted list is returned and the caller applies
    PMBOT_TOP_MARKETS lazily (the pipeline counts only candidates that pass the fresh check).
    """
    now = now or datetime.now(timezone.utc)
    candidates: list[Phase3Candidate] = []
    skipped = {"cooldown": 0, "open_bet": 0, "fresh": 0}  # promoted markets not queued, by reason (logged only)
    ineligible: Counter[str] = Counter()  # dropped before the cap: gate-ineligible on stored data (logged only)
    gate_knobs = extract_filter_directives(vault.read_directives())

    for path in vault.iter_dir_files("filters", ".md"):
        market_id = path.stem
        record = vault.read_market_record(market_id, "filters")
        if record is None or is_inactive(record) or gate.is_retired(record):
            continue
        if not record.get("passed"):
            continue
        state = record.get("research_state")
        fm = _error_free_active_fm(vault, market_id)
        if fm is None:
            if (
                isinstance(state, dict)
                and state.get("outcome") in _SKIP_OUTCOMES
                and _attempt_cooldown_active(state, _as_float(record.get("last_q")), now)
            ):
                skipped["cooldown"] += 1
                continue
            kind: Phase3Kind = "initial"
        else:
            trade = vault.read_trade_log_dict(market_id)
            if trade is not None and _open_trade_shows_bet_not_edge_dq(trade):
                skipped["open_bet"] += 1
                continue
            if record.get("refresh_reason") != "price_move" and not _refresh_reason(
                vault, market_id, fm, state, None, now
            ):
                skipped["fresh"] += 1
                continue
            kind = "refresh"
        # Cheap pre-cap gate check on the stored record, so the cap's slots go to researchable markets.
        # Missing data keeps the candidate; the full check in phase 3 stays as the safety net.
        ok, why = gate.window_eligibility(record.get("end_date"), record.get("last_q"), gate_knobs, now)
        if not ok:
            ineligible[why] += 1
            continue
        candidates.append(
            Phase3Candidate(market_id=market_id, kind=kind, filter_record=record)
        )

    log.info(
        "[PHASE 3 queue] candidates=%d skip_fresh=%d skip_cooldown=%d skip_open_bet=%d skip_ineligible=%d%s",
        len(candidates), skipped["fresh"], skipped["cooldown"], skipped["open_bet"],
        sum(ineligible.values()),
        " (" + ", ".join(f"{r}={n}" for r, n in sorted(ineligible.items())) + ")" if ineligible else "",
    )
    k = knobs.snapshot()
    candidates.sort(key=lambda c: queue_sort_key(c, k, now))
    cap = top_qualitative_markets()
    if apply_cap and len(candidates) > cap:
        log.info(
            "[PHASE 3 queue] capping qualitative queue: %d -> %d (PMBOT_TOP_MARKETS)",
            len(candidates),
            cap,
        )
        return candidates[:cap]
    return candidates


def _triage_shadow_pending(vault: ObsidianManager) -> list[dict[str, Any]]:
    """Retired filter records whose triage reject awaits its measure-only quick estimate."""
    out = []
    for path in vault.iter_dir_files("filters", ".md"):
        record = vault.read_market_record(path.stem, "filters")
        triage = (record or {}).get("triage")
        if (
            record is not None
            and gate.is_retired(record)
            and not is_inactive(record)
            and isinstance(triage, dict)
            and triage.get("triage_shadow") == "pending"
        ):
            out.append({**record, "market_id": path.stem})
    return sorted(out, key=lambda r: r["market_id"])


def _run_triage_shadows(
    vault: ObsidianManager,
    runner: AgentRunner,
    directives: str,
    today: str,
    over_budget: Callable[[], bool],
) -> int:
    """Measure-only quick estimates for pending triage rejects (max per tick; no escalation/trade)."""
    # Pick this tick's shadows first so their quick estimates go out as one (batchable) call set.
    picked: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for record in _triage_shadow_pending(vault):
        if len(picked) >= TRIAGE_SHADOW_MAX_PER_TICK or over_budget():
            break
        row = scraper.fetch_market_row(record["market_id"])
        if row is None or market_data_pricing_error(row.market_data):
            continue  # stays pending; retried next tick
        market_row = row.model_dump()
        _carry_filter_signals(market_row["market_data"], record)
        picked.append((record, market_row))
    shadow_runner = prefetch_runner(
        runner, "deep_researcher",
        # Only primary-arm markets are batched: a batch uses the role's configured model, while the judge-model
        # A/B routes the others per call (invoke_deep_researcher).
        [
            _triage_shadow_payload(mr, directives, today) for _rec, mr in picked
            if judge_model.arm_for(mr["market_id"]) == evidence.JUDGE_MODEL_PRIMARY
        ],
    )
    for record, market_row in picked:
        market_id = record["market_id"]
        with market_quarantine(vault, market_id, "phase3"):
            _triage_shadow_quick(vault, shadow_runner, market_row, directives, today, record["triage"])
            _write_filter_state(
                vault, market_id, record,
                triage={**record["triage"], "triage_shadow": "done"},
            )
    return len(picked)


@dataclass
class _Job:
    """One market selected for the FULL stage."""

    candidate: Phase3Candidate
    row: dict[str, Any]
    shadow: bool = False  # measure-only FULL run of a quick no_divergence skip
    quick: dict[str, Any] | None = None  # quick p/p_low/p_high, shadow jobs only

    @property
    def market_id(self) -> str:
        return self.candidate.market_id

    @property
    def refresh(self) -> bool:
        return self.candidate.kind == "refresh"

    @property
    def event_id(self) -> str | None:
        md = self.row.get("market_data") or {}
        event_id = md.get("event_id") or self.candidate.filter_record.get("event_id")
        return str(event_id) if event_id else None

    @property
    def country(self) -> str | None:
        """Triage country (ISO-2 upper case); ``None`` when missing or ``global`` (no per-country cap)."""
        triage = self.candidate.filter_record.get("triage")
        country = str(triage.get("country") or "").strip() if isinstance(triage, dict) else ""
        return country.upper() if len(country) == 2 and country.isalpha() else None


def _apply_concentration_caps(
    jobs: list[_Job],
    max_per_event: int = MAX_FULL_PER_EVENT_PER_TICK,
    max_per_country: int = MAX_FULL_PER_COUNTRY_PER_TICK,
) -> tuple[list[_Job], list[_Job]]:
    """Split ranked FULL ``jobs`` into (kept, deferred): per ``event_id`` and per triage country caps.

    Order is the queue's rank, so the best-ranked market of an event / country is kept. Deferred markets are not
    failed: nothing is recorded, and they stay candidates for the next tick. A job without an event id or country
    is not capped on that axis.
    """
    kept: list[_Job] = []
    deferred: list[_Job] = []
    per_event: Counter[str] = Counter()
    per_country: Counter[str] = Counter()
    for job in jobs:
        event, country = job.event_id, job.country
        if event and per_event[event] >= max_per_event:
            log.info("[PHASE 3] %s: skip:event_cap (event %s already has %d FULL this tick)", job.market_id[:10], event, max_per_event)
            deferred.append(job)
            continue
        if country and per_country[country] >= max_per_country:
            log.info("[PHASE 3] %s: skip:country_cap (country %s already has %d FULL this tick)", job.market_id[:10], country, max_per_country)
            deferred.append(job)
            continue
        if event:
            per_event[event] += 1
        if country:
            per_country[country] += 1
        kept.append(job)
    return kept, deferred


def _run_full_stage(
    vault: ObsidianManager,
    runner: AgentRunner,
    directives: str,
    jobs: list[_Job],
    over_budget: Callable[[], bool],
) -> list[dict[str, Any]]:
    """Run FULL research for ``jobs``: events in parallel, same-event markets sequentially.

    Every market gets its own crux plan and evidence bundle (a sibling's cruxes are framed for another outcome);
    only raw per-query web results are shared, through the query cache. Vault writes are per-market atomic files.
    """
    if not jobs:
        return []
    groups: dict[Any, list[_Job]] = {}
    for job in jobs:
        groups.setdefault(job.event_id or ("solo", job.market_id), []).append(job)

    # (The architect depends on the scout's output, so it cannot be prefetched as one batch.)
    abort = threading.Event()

    def run_group(group: list[_Job]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for job in group:
            if abort.is_set():
                break
            if over_budget():
                log.info(
                    "[PHASE 3] tick budget exhausted; not starting %s", job.market_id
                )
                continue
            result = None
            try:
                with market_quarantine(vault, job.market_id, "phase3"):
                    extra = {"shadow": True, "quick": job.quick} if job.shadow else {}
                    result = p3_full._research_market(
                        vault, runner, job.row, directives,
                        refresh=job.refresh, **extra,
                    )
            except InfraUnavailable:
                abort.set()
                raise
            if result is not None and not job.shadow:
                out.append(result)
        return out

    results: list[dict[str, Any]] = []
    infra: BaseException | None = None
    with ThreadPoolExecutor(max_workers=research_workers()) as pool:
        futures = [pool.submit(run_group, g) for g in groups.values()]
        for fut in futures:
            try:
                results.extend(fut.result())
            except InfraUnavailable as exc:
                infra = infra or exc
    if infra is not None:
        raise infra
    return results


def phase3_qualitative_pipeline(
    vault: ObsidianManager,
    runner: AgentRunner = spawn_agent,
) -> list[dict[str, Any]]:
    """QUICK stage -> Hub decision -> FULL stage; persist research to ``02_Active_Research/``.

    Candidates are processed in gate-score order. QUICK (<= ``PMBOT_QUICK_RESEARCH_BUDGET``
    markets) is one price-blind Deep Researcher call without A-IQ data; the Hub skips markets
    where q lies inside a narrow ``[p_low, p_high]`` and escalates the rest. FULL
    (<= ``PMBOT_FULL_RESEARCH_BUDGET``) is Briefer -> A-IQ -> 3 Deep Researcher samples.
    Refresh candidates go straight to FULL. No new market starts after
    ``PMBOT_RESEARCH_TICK_BUDGET_SEC``.
    """
    log.info("[PHASE 3] Research pipeline")
    directives = vault.read_directives()
    knobs = extract_filter_directives(directives)
    queue = build_phase3_queue(vault, apply_cap=False)
    cap = top_qualitative_markets()
    accepted = scanned = 0
    started = time.monotonic()
    budget_sec = research_tick_budget_sec()

    def over_budget() -> bool:
        return time.monotonic() - started >= budget_sec

    now = datetime.now(timezone.utc)
    today = today_date()
    quick_left = cost_cap.effective_budget("quick", vault, now)
    to_full: list[_Job] = []
    shadow_jobs: list[_Job] = []
    quick_counts: Counter[str] = Counter()

    for candidate in queue:
        market_id = candidate.market_id
        if accepted >= cap:
            break
        if over_budget():
            log.info("[PHASE 3] tick budget exhausted; stopping the QUICK scan")
            break
        scanned += 1
        row = scraper.fetch_market_row(market_id)
        if row is None:
            log.warning(
                "[PHASE 3] skip %s: could not hydrate market row from scraper",
                market_id,
            )
            continue

        pricing_err = market_data_pricing_error(row.market_data)
        if pricing_err:
            # Transient data gap: skip this tick, never blacklist.
            log.warning("[PHASE 3] skip %s this tick: %s", market_id, pricing_err)
            continue

        market_row = row.model_dump()
        _carry_filter_signals(market_row["market_data"], candidate.filter_record)
        q = scraper.select_q(row.market_data)
        with market_quarantine(vault, market_id, "phase3"):
            if candidate.kind == "refresh":
                ok, why = gate.eligibility(row.market_data, knobs)
                if not ok:
                    log.info("[PHASE 3] skip refresh of %s: %s", market_id, why)
                    continue
                accepted += 1
                to_full.append(_Job(candidate, market_row))
                quick_counts["refresh"] += 1
                continue
            accepted += 1  # passed the fresh checks: takes one PMBOT_TOP_MARKETS slot
            state = candidate.filter_record.get("research_state")
            if (
                isinstance(state, dict)
                and state.get("stage") == "quick"
                and state.get("outcome") == "escalate"
                and _attempt_cooldown_active(state, q, now)
            ):
                to_full.append(_Job(candidate, market_row))  # quick already escalated it
                log.info("[QUICK] %s: reuse earlier quick escalate → escalate_full", market_id[:10])
                quick_counts["cached_escalate"] += 1
                continue
            if quick_left <= 0:
                log.info("[QUICK] %s: no quick estimate → skip:quick_budget", market_id[:10])
                quick_counts["skip_quick_budget"] += 1
                continue
            quick_left -= 1
            quick = _quick_stage(vault, runner, market_row, directives, today)
            quick_counts[quick.outcome] += 1
            if quick.outcome == "escalate":
                to_full.append(_Job(candidate, market_row))
            elif (
                quick.outcome == "skip"
                and len(shadow_jobs) < SHADOW_MAX_PER_TICK
                and evidence.is_shadow(market_id)
            ):
                shadow_jobs.append(_Job(
                    candidate, market_row, shadow=True,
                    quick={"p": quick.p, "p_low": quick.p_low, "p_high": quick.p_high},
                ))

    log.info(
        "[PHASE 3] queue cap (PMBOT_TOP_MARKETS=%d): accepted=%d scanned=%d of %d queued",
        cap, accepted, scanned, len(queue),
    )
    log.info(
        "[PHASE 3] quick outcomes: %s",
        ", ".join(f"{k}={quick_counts.get(k, 0)}" for k in
                  ("escalate", "skip", "failed", "cached_escalate", "refresh", "skip_quick_budget")),
    )
    to_full, capped = _apply_concentration_caps(to_full)
    if capped:
        log.info("[PHASE 3] concentration caps: %d FULL deferred to the next tick", len(capped))
    selected = to_full[: cost_cap.effective_budget("full", vault, now)]
    if len(to_full) > len(selected):
        log.info(
            "[PHASE 3] FULL budget: %d escalated, %d deferred to the next tick",
            len(to_full), len(to_full) - len(selected),
        )
    if shadow_jobs:
        log.info("[PHASE 3] shadow FULL runs: %d (measure only, appended after real escalations)", len(shadow_jobs))
    researched = _run_full_stage(
        vault, runner, directives, selected + shadow_jobs, over_budget
    )
    log.info("[PHASE 3] researched count=%d", len(researched))
    # Last, so measure-only triage shadows never displace real quick/FULL work.
    _run_triage_shadows(vault, runner, directives, today, over_budget)
    return researched


def phase3_research_market(
    vault: ObsidianManager,
    market_id: str,
    runner: AgentRunner = spawn_agent,
    *,
    kind: Phase3Kind = "initial",
) -> dict[str, Any] | None:
    """Run the FULL stage for one market without scanning ``01_Filters/`` (no QUICK stage)."""
    log.info("[PHASE 3] research single market market_id=%s kind=%s", market_id, kind)
    row = scraper.fetch_market_row(market_id)
    if row is None:
        log.warning(
            "[PHASE 3] skip %s: could not hydrate market row from scraper",
            market_id,
        )
        return None

    pricing_err = market_data_pricing_error(row.market_data)
    if pricing_err:
        log.warning("[PHASE 3] skip %s this tick: %s", market_id, pricing_err)
        return None

    directives = vault.read_directives()
    market_row = row.model_dump()
    _carry_filter_signals(market_row["market_data"], vault.read_filter_log(market_id))
    with market_quarantine(vault, market_id, "phase3"):
        return p3_full._research_market(
            vault, runner, market_row, directives, refresh=(kind == "refresh")
        )
    return None
