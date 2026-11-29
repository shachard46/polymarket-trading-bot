"""Phase 6 - Macro-learning loop (Overseer): auto-revert, bounded directive proposals."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from obsidian_utils import ObsidianManager, VaultWriteError
from config.trading_constants import (
    AUTO_REVERT_BRIER_WORSE_BY,
    DECLINE_COOLDOWN_RUNS,
    OWNER_TEXT_FORBIDDEN_PATTERNS,
    AUTO_REVERT_MIN_SCORED,
    BOUNDS,
    FILTERS,
    KNOB_COOLDOWN_VERSIONS,
)
import json
import re

from config.overseer_knobs import knob_defaults
from config.trading_constants import OVERSEER_MAX_INTERVAL_SEC
from orchestrator import directives as dirs
from orchestrator import failure_tags, gate, ledger, notify, overseer_digest, price_watch, stats
from orchestrator import notebook as nbk
from orchestrator.config import OVERSEER_INTERVAL_SEC, overseer_min_new_resolved
from orchestrator.directives import (
    DirectiveBoundsError,
    changed_knobs,
    directive_sections,
    directives_equivalent,
    effective_knobs,
    normalize_overseer_output,
    validate_directive_change,
    validate_directive_text,
)
from orchestrator.phases.agent_call import run_structured_agent
from orchestrator.phases.common import log
from orchestrator.runner import AgentRunner, spawn_agent

PHASE6_MAX_POST_MORTEMS = 15
OVERSEER_STATS_MAX_CHARS = 120_000  # stats.md is cut here; dropped ## sections are logged at WARNING
PHASE6_MAX_POST_MORTEM_CHARS = 5 * 1024
PHASE6_MAX_TOTAL_CHARS = 90 * 1024



def _bounded_post_mortems(vault: ObsidianManager) -> list[dict[str, Any]]:
    """Most recent post-mortems by mtime, each truncated, within a total size cap."""
    paths = sorted(vault.iter_post_mortems(), key=lambda p: p.stat().st_mtime, reverse=True)
    batch: list[dict[str, Any]] = []
    total = 0
    for path in paths[:PHASE6_MAX_POST_MORTEMS]:
        content = path.read_text(encoding="utf-8")[:PHASE6_MAX_POST_MORTEM_CHARS]
        if total + len(content) > PHASE6_MAX_TOTAL_CHARS:
            break
        total += len(content)
        batch.append({"market_id": path.stem, "content": content})
    dropped = len(paths) - len(batch)
    if dropped:
        log.info(
            "[PHASE 6] sending %d of %d post-mortems (%d dropped by size/count caps)",
            len(batch),
            len(paths),
            dropped,
        )
    return batch


def _cap_stats(stats_md: str) -> str:
    """``stats_md`` cut at ``OVERSEER_STATS_MAX_CHARS``; the dropped ``## `` sections are named in a WARNING."""
    if len(stats_md) <= OVERSEER_STATS_MAX_CHARS:
        return stats_md
    cut = stats_md[:OVERSEER_STATS_MAX_CHARS]
    heads = [(m.start(), m.group(1).strip()) for m in re.finditer(r"^## (.+)$", stats_md, flags=re.M)]
    ends = [h[0] for h in heads[1:]] + [len(stats_md)]
    dropped = []
    for (start, name), end in zip(heads, ends):
        if start >= len(cut):
            dropped.append(name)
        elif end > len(cut):
            dropped.append(f"{name} (truncated)")
    log.warning("[PHASE 6] stats_md is %d chars, cap %d: dropped/truncated sections: %s",
                len(stats_md), OVERSEER_STATS_MAX_CHARS, ", ".join(dropped) or "(none named)")
    return cut


def _resolved_by_kind(rows: list[dict[str, Any]], order: list[str], last_count: int) -> dict[str, Any]:
    """Resolved markets by scoring group: new since the last Overseer run, and all time.

    The ledger is append-only, so ``order`` (markets by first resolution) after the first ``last_count``
    entries are the new ones.
    """
    kind = stats.market_groups(rows)
    new = order[last_count:] if last_count < len(order) else []

    def count(ids: list[str]) -> dict[str, int]:
        out: dict[str, int] = {}
        for m in ids:
            out[kind.get(m, "system")] = out.get(kind.get(m, "system"), 0) + 1
        return dict(sorted(out.items()))

    return {"new_since_last_run": count(new), "all_time": count(order)}


def _directives_frontmatter(vault: ObsidianManager) -> dict[str, Any]:
    from orchestrator.research import split_yaml_frontmatter_markdown

    text = vault.read_directives()
    try:
        return split_yaml_frontmatter_markdown(text)[0] if text.strip() else {}
    except ValueError:
        return {}


def _bounds_payload(vault: ObsidianManager, current_md: str) -> list[dict[str, Any]]:
    """The Overseer-facing bounds table: per knob current/default/min/max/step/cooldown."""
    knobs = effective_knobs(current_md)
    fm = _directives_frontmatter(vault)
    klc = fm.get("knob_last_changed") if isinstance(fm.get("knob_last_changed"), dict) else {}
    next_version = vault.latest_directives_version() + 1
    defaults = knob_defaults()
    rows = []
    for key, b in BOUNDS.items():
        try:
            at = int(klc.get(key))
        except (TypeError, ValueError):
            at = None
        rows.append({
            "knob": key,
            "current": knobs[key],
            "default": defaults[key],
            "min": b["min"],
            "max": b["max"],
            "max_step_frac": b["max_step_frac"],
            "max_step_abs": b.get("max_step_abs"),
            "last_changed_version": at,
            "locked": at is not None and next_version - at < KNOB_COOLDOWN_VERSIONS,
        })
    return rows


def _floor_met(nb: Any, hypothesis_ids: list[str]) -> bool:
    """True when at least one cited, non-dropped hypothesis meets the code floor."""
    return any(nbk.meets_floor(h) for h in nb.hypotheses if h.id in hypothesis_ids and h.status != "dropped")


def _auto_revert_if_worse(vault: ObsidianManager, rows: list[dict[str, Any]]) -> bool:
    """Restore the previous directives version when the current one scores clearly worse.

    Compares model Brier (stats helpers grouped by ledger ``directive_version``) once the current
    version has ``AUTO_REVERT_MIN_SCORED`` resolved scored markets (and so does the previous one).
    A version that is itself a restore is never reverted (no flip-flopping).
    """
    current = ledger.current_directive_version(vault)
    previous = current - 1
    fm = _directives_frontmatter(vault)
    if previous < 1 or fm.get("restored_from") is not None:
        return False
    if vault.read_directives_version(previous) is None:
        return False
    by_version = stats.brier_by_directive_version(rows)
    n_cur, b_cur = by_version.get(current, (0, 0.0))
    n_prev, b_prev = by_version.get(previous, (0, 0.0))
    if n_cur < AUTO_REVERT_MIN_SCORED or n_prev < AUTO_REVERT_MIN_SCORED:
        return False
    # Compare the paired diff Brier(p) - Brier(q) per version (full research only): it cancels the market
    # difficulty of the period. Revert only when worse by > AUTO_REVERT_BRIER_WORSE_BY AND the CI excludes 0.
    diffs = stats.diffs_by_directive_version(rows)
    (d_cur, c_cur), (d_prev, c_prev) = diffs[current], diffs[previous]
    gap = sum(d_cur) / len(d_cur) - sum(d_prev) / len(d_prev)
    if gap <= AUTO_REVERT_BRIER_WORSE_BY:
        return False
    lo, hi = stats.bootstrap_two_sample_diff_ci(d_cur, d_prev, c_cur, c_prev)
    if lo <= 0:
        log.info("[PHASE 6] v%d is worse than v%d by %.4f but the 90%% CI [%.4f, %.4f] includes 0: no revert",
                 current, previous, gap, lo, hi)
        return False
    reason = (
        f"auto-revert: v{current} (n={n_cur}) is worse than v{previous} (n={n_prev}) on the paired "
        f"Brier(p) - Brier(q) by {gap:.4f} (> {AUTO_REVERT_BRIER_WORSE_BY}, 90% cluster CI [{lo:.4f}, {hi:.4f}] "
        f"excludes 0); model Brier {b_cur:.4f} vs {b_prev:.4f}"
    )
    new_version = vault.restore_directives(previous, reason)
    vault.patch_directives_frontmatter({"last_overseer_at": datetime.now(timezone.utc).isoformat()})
    log.error("[PHASE 6] !!! DIRECTIVES AUTO-REVERTED: %s -> restored as v%d; Overseer skipped",
              reason, new_version)
    return True


def phase6_macro_learning_loop(
    vault: ObsidianManager,
    runner: AgentRunner = spawn_agent,
) -> None:
    """Stats + failure classes + post-mortems -> Overseer -> bounded, versioned directives.

    Two calls per run (investigator, then decider) over a code-built digest and notebook; a change needs a
    cited hypothesis that meets the code floor. Order: (1) auto-revert a version that scores clearly worse than its predecessor (and skip the
    Overseer); (2) run only if ``OVERSEER_INTERVAL_SEC`` has passed since the last run and either >=
    ``OVERSEER_MIN_NEW_RESOLVED`` new resolved markets exist or ``OVERSEER_MAX_INTERVAL_SEC`` has passed; (3) a proposal that violates the bounds is
    rejected whole and the old directives stay.
    """
    log.info("[PHASE 6] Macro-learning loop (Overseer)")
    rows = list(ledger.iter_rows(vault))
    if _auto_revert_if_worse(vault, rows):
        return

    fm = _directives_frontmatter(vault)
    now = datetime.now(timezone.utc)
    last_at = gate._parse_ts(fm.get("last_overseer_at"))
    if last_at is not None and (now - last_at).total_seconds() < OVERSEER_INTERVAL_SEC:
        log.info("[PHASE 6] skipped: last Overseer run %s is under the minimum interval", last_at)
        return
    # Unique resolved markets (a market with several resolution rows counts once). The count is stored under
    # the old key; a count written by the previous row-counting code is >= the unique count, so migrating
    # never triggers a spurious run.
    resolved_order = stats.resolved_markets_in_order(rows)
    n_resolved = len(resolved_order)
    try:
        last_count = int(fm.get("last_overseer_ledger_count") or 0)
    except (TypeError, ValueError):
        last_count = 0
    need = overseer_min_new_resolved()
    weekly = last_at is not None and (now - last_at).total_seconds() >= OVERSEER_MAX_INTERVAL_SEC
    if n_resolved - last_count < need and not weekly:
        log.info(
            "[PHASE 6] skipped: %d new resolutions since the last Overseer run (need %d)",
            n_resolved - last_count, need,
        )
        return

    try:
        stats.write_stats(vault)
    except Exception:  # noqa: BLE001 - fall back to computing in memory
        log.exception("[PHASE 6] write_stats failed")
    stats_path = vault._dirs["system"] / "stats.md"
    stats_md = stats_path.read_text(encoding="utf-8") if stats_path.exists() else ""
    current = vault.read_directives()
    class_counts, candidate_tags = failure_tags.overseer_failure_views(
        stats.failure_class_counts(rows), failure_tags.load_registry(vault)
    )
    resolved_by_kind = _resolved_by_kind(rows, resolved_order, last_count)
    bounds = _bounds_payload(vault, current)

    # Step 0 (code): update the notebook and build the digest.
    run_id = now.isoformat()
    pw_rows = price_watch.read_watch_rows(vault)
    nb = nbk.update_all(vault.read_notebook(), rows, pw_rows, run_id, now)
    digest = overseer_digest.build_digest(rows, pw_rows, nb, now)

    # Step 1: investigator. A failure skips the whole run (nothing written, run not counted).
    inv, reason = run_structured_agent(runner, "overseer_investigator", {
        "digest": digest, "notebook": nb.model_dump(mode="json"), "bounds": bounds,
        "current_directives": current, "resolved_by_kind": resolved_by_kind,
    })
    if reason:
        log.error("Overseer investigator failed: %s - keeping prior directives, run not counted", reason)
        return
    nb, rejected = nbk.apply_updates(nb, inv.get("notebook_updates") or [], run_id, rows, pw_rows, now)
    for r in rejected:
        log.warning("[PHASE 6] notebook update rejected (investigator): %s", r)
    requests = [{"slice": i.get("slice"), "why": i.get("why")} for i in inv.get("investigate") or [] if isinstance(i, dict)]
    requests += [{"section": name} for name in inv.get("stats_sections") or []]
    details = overseer_digest.build_details(requests, rows, pw_rows, vault, stats_md)

    # Step 2: decider.
    digest = overseer_digest.build_digest(rows, pw_rows, nb, now)
    parsed, reason = run_structured_agent(runner, "overseer", {
        "digest": digest,
        "notebook": nb.model_dump(mode="json"),
        "details": details,
        "post_mortems": _bounded_post_mortems(vault),
        "current_directives": current,
        "resolved_by_kind": resolved_by_kind,
        "failure_class_counts": class_counts,
        "candidate_failure_tags": candidate_tags,
        "bounds": bounds,
    })
    if reason:
        log.error("Overseer failed: %s - keeping prior directives", reason)
        return
    bad = dirs.validate_overseer_structure(parsed)
    if bad:  # fail safe: a malformed decision rejects the whole output; nothing is written, run not counted
        log.error("Overseer output rejected: %s - nothing written, keeping prior directives (v%d)", bad,
                  ledger.current_directive_version(vault))
        return
    nb, rejected = nbk.apply_updates(nb, parsed.get("notebook_updates") or [], run_id, rows, pw_rows, now)
    for r in rejected:
        log.warning("[PHASE 6] notebook update rejected (decider): %s", r)
    vault.write_notebook(nb)

    hypothesis_ids = [str(i) for i in parsed.get("hypothesis_ids") or []]
    proposal_text = parsed.get("proposal") if isinstance(parsed.get("proposal"), dict) else {}
    approval = notify.approve_directives_enabled()
    # Approval on: trial decisions only change anything after a yes vote (they go into the proposal).
    # Approval off: they apply at once.
    applied, rejected = dirs.apply_trial_decisions(
        vault, parsed.get("trial_decisions") or [], hypothesis_ids=hypothesis_ids, check_only=approval)
    for r in rejected:
        log.warning("[PHASE 6] trial decision rejected: %s", r)
    pending_trials = applied if approval else []
    if applied and not approval:
        log.info("[PHASE 6] trial decisions applied: %s", applied)
        current = vault.read_directives()  # a drop writes a new version; build the change on top of it

    parsed = normalize_overseer_output(parsed, current)  # Hub renders the structured reply
    proposal = parsed.get("new_directives_markdown")
    if approval and isinstance(proposal, str):
        proposal = _strip_trial_conflicts(current, proposal, pending_trials)
        parsed = {**parsed, "new_directives_markdown": proposal}
    unchanged = False
    try:
        unchanged = directives_equivalent(current, proposal)
    except (ValueError, TypeError, AttributeError):
        pass  # malformed: let write_directives reject it
    main_dropped = False
    if not unchanged and not _floor_met(nb, hypothesis_ids):
        log.warning("[PHASE 6] floor gate: change dropped, no cited hypothesis %s meets the floor "
                    "(tracked in >= %d runs with >= %d independent events)",
                    hypothesis_ids or "(none cited)", nbk.NOTEBOOK_MIN_RUNS, nbk.NOTEBOOK_MIN_CLUSTERS)
        unchanged = main_dropped = True
    hits = [] if unchanged else _declined_hits(_directives_frontmatter(vault), nb, current, proposal)
    if hits:
        log.warning("[PHASE 6] declined-direction block: change dropped, %s", "; ".join(hits))
        unchanged = main_dropped = True
    parsed = {k: parsed[k] for k in ("new_directives_markdown", "rationale", "error") if k in parsed}
    version = ledger.current_directive_version(vault)
    if (not unchanged or pending_trials) and approval:
        # Same guards as write_directives, but nothing is applied: the proposal waits for a vote.
        if unchanged:  # trial decisions only: the directives text stays as it is
            parsed = {**parsed, "new_directives_markdown": current}
        if main_dropped:  # What/Why must not describe the change that was dropped
            proposal_text = _trial_only_proposal(proposal_text, pending_trials)
        if _write_directive_proposal(vault, parsed, current, stats_md, n_resolved, now,
                                     proposal=proposal_text, hypothesis_ids=hypothesis_ids,
                                     trial_decisions=pending_trials, nb=nb, run_id=run_id,
                                     has_change=not unchanged) is None:
            _count_run(vault, n_resolved, now)  # notebook already written: the run happened, do not repeat it
            return
        _set_hypothesis_status(vault, hypothesis_ids, "proposed", only_from=("watching",))
        log.info("[PHASE 6] directive proposal written to the concierge outbox; awaiting vote")
        return
    if not unchanged:
        try:
            vault.write_directives(parsed)
        except VaultWriteError as exc:
            log.error(
                "Directives rejected: %s - keeping prior directives (v%d)",
                exc.cause, version,
            )
            _count_run(vault, n_resolved, now)  # notebook already written: the run happened, do not repeat it
            return
    else:
        log.info("[PHASE 6] Overseer proposed no change; keeping v%d", version)
    vault.patch_directives_frontmatter(
        {"last_overseer_ledger_count": n_resolved, "last_overseer_at": now.isoformat()}
    )


# ---------------------------------------------------------------- directive approval (concierge)

_PROPOSAL_DIFF_CHARS = 4000
_PROPOSAL_FIELDS = ("what", "why", "evidence", "expected_effect", "how_we_know")
_PROPOSAL_FIELD_CHARS = 600

# Plain-language names for how a hypothesis' effect is measured (never show the code names to the owner).
EFFECT_LABELS = {
    "brier_p_minus_q": "our accuracy minus market's (lower = we're better)",
    "brier_q_vs_full": "market's accuracy in this slice minus in researched markets (lower = market was more accurate here)",
    "brier_q_vs_rest": "market's accuracy in this slice minus the rest of its group (lower = market was more accurate here)",
    "toward": "share of the gap to our guess that the price closed (higher = price moved our way)",
    "big_move_share": "share of markets whose price moved a lot",
    "big_move_vs_full": "big-move share minus researched markets'",
    "arm_diff": "new text minus old text accuracy (lower = new is better)",
}
EFFECT_SHORT = {
    "brier_p_minus_q": "us minus market, lower = we're better",
    "brier_q_vs_full": "market accuracy here minus researched markets",
    "brier_q_vs_rest": "market accuracy here minus rest of group",
    "toward": "price closed this share of the gap to our guess",
    "big_move_share": "share with a big price move",
    "big_move_vs_full": "big-move share minus researched markets'",
    "arm_diff": "new text minus old, lower = new is better",
}


def _text_diff(old_md: str, new_md: str) -> str:
    """Compact unified diff of the changed text sections (capped), for the proposal."""
    import difflib

    old_s, new_s = directive_sections(old_md), directive_sections(new_md)
    chunks = []
    for name in ("Research Protocol", "Risk Constraints", "Output Requirements"):
        a, b = old_s.get(name, ""), new_s.get(name, "")
        if a == b:
            continue
        lines = difflib.unified_diff(a.splitlines(), b.splitlines(), f"{name} (current)", f"{name} (proposed)",
                                     n=1, lineterm="")
        chunks.append("\n".join(lines))
    if not chunks:
        return ""
    out = "```diff\n" + "\n".join(chunks) + "\n```"
    if len(out) > _PROPOSAL_DIFF_CHARS:
        out = out[:_PROPOSAL_DIFF_CHARS] + "\n... (diff truncated)\n```"
    return out


def _strip_trial_conflicts(current_md: str, new_md: str, decisions: list[dict[str, Any]]) -> str:
    """Approval mode: apply the trial rule of ``write_directives`` in advance, after the pending trial decisions.

    A section change for an agent whose trial keeps running (not promoted or dropped in this same proposal) would be
    refused on the yes vote, so it is removed before sending (WARNING).
    """
    running = set(dirs.agent_trials(current_md)) - {d["agent"] for d in decisions or []}
    old_s, new_s = dirs.agent_sections(current_md), dirs.agent_sections(new_md)
    revert = {a: old_s.get(a) for a in sorted(running) if a != "post_mortem" and old_s.get(a, "") != new_s.get(a, "")}
    if not revert:
        return new_md
    log.warning("[PHASE 6] section change removed from the proposal: a trial is still running for %s "
                "(promote or drop it first)", ", ".join(revert))
    return dirs.render_directives(new_md, filters={}, agent_sections=revert)


def _trial_only_proposal(proposal: dict[str, Any] | None, decisions: list[dict[str, Any]]) -> dict[str, Any]:
    """What/Why for a proposal whose main change did not pass the code floor: describe only the trial decisions."""
    verb = {"promote": "Keep", "drop": "Drop"}
    what = "; ".join(f"{verb.get(d['action'], d['action'].title())} the new {d['agent']} guidance" for d in decisions)
    note = "(Overseer's reasoning was about a change that did not pass the safety floor)"
    return {**(proposal or {}), "what": what, "why": note}


def _count_run(vault: ObsidianManager, n_resolved: int, now: datetime) -> None:
    vault.patch_directives_frontmatter(
        {"last_overseer_ledger_count": n_resolved, "last_overseer_at": now.isoformat()})


def _new_proposal_id(vault: ObsidianManager, new_version: int, now: datetime) -> str:
    """``directive-v<N>-<UTC timestamp>``: unique even when a trial-only proposal does not bump the version."""
    base = f"{notify.DIRECTIVE_ID_PREFIX}v{new_version}-{now.astimezone(timezone.utc).strftime('%Y%m%dT%H%M%S')}"
    outbox, inbox = notify.outbox_dir(vault), notify.inbox_dir(vault)
    taken = lambda pid: any(p.exists() for p in (  # noqa: E731
        _pending_dir(vault) / f"{pid}.json", outbox / f"{pid}.md", outbox / "_done" / f"{pid}.md",
        outbox / "_done" / f"{pid}.json", inbox / f"vote-{pid}.json", inbox / "_done" / f"vote-{pid}.json"))
    pid, n = base, 1
    while taken(pid):
        n += 1
        pid = f"{base}-{n}"
    return pid


def _supersede_open_proposals(vault: ObsidianManager, now: datetime) -> None:
    """A new proposal replaces any still-open one: the old one expires and its hypotheses go back to watching."""
    outbox = notify.outbox_dir(vault)
    for pend in sorted(_pending_dir(vault).glob(f"{notify.DIRECTIVE_ID_PREFIX}v*.json")):
        prop = notify.read_json(pend) or {}
        _set_hypothesis_status(vault, list(prop.get("hypothesis_ids") or []), "watching", only_from=("proposed",))
        for p in (pend, outbox / f"{pend.stem}.md"):
            if p.exists():
                notify.move_to_done(p)
        log.info("[PHASE 6] directive proposal %s superseded by a newer proposal (expired)", pend.stem)


def _pending_dir(vault: ObsidianManager):
    path = notify.outbox_dir(vault) / "_pending"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _fmt(x: Any) -> str:
    return "n/a" if x is None else f"{x:+.3f}"


def _numbers_lines(nb: Any, ids: list[str]) -> list[str]:
    """Lines for 'Numbers from the data': read from the notebook (computed by code), never from the Overseer's text.

    Each hypothesis is a ``- **id** statement`` line followed by indented detail lines, one of them a ``compact:``
    line that the Discord message uses.
    """
    out: list[str] = []
    for h in nb.hypotheses:
        if h.id not in ids:
            continue
        last = h.history[-1] if h.history else None
        sl = ", ".join(f"{k}={v}" for k, v in h.test.slice.model_dump(exclude_none=True).items()) or "all markets"
        test = h.test.kind + (f" at {h.test.checkpoint}" if h.test.checkpoint else "") + (f" for {h.test.agent}" if h.test.agent else "")
        out.append(f"- **{h.id}** {h.statement}")
        out.append(f"  - test: {test}; slice: {sl}")
        if last is None:
            out.append("  - no evidence points yet")
            continue
        label = EFFECT_LABELS.get(last.effect_kind or "", "effect size")
        short = EFFECT_SHORT.get(last.effect_kind or "", "effect size")
        out.append(f"  - n={last.n_markets} markets, events={last.n_clusters} independent events, runs={len(h.history)}, "
                   f"first seen {h.created_run}")
        extra = ""
        if last.share is not None:
            extra = f"; share {last.share:.2f}" + (f" vs {last.baseline_share:.2f}" if last.baseline_share is not None else "")
        out.append(f"  - latest effect {_fmt(last.effect)} (90% CI {_fmt(last.ci_low)} to {_fmt(last.ci_high)}): {label}{extra}")
        for pt in h.history:
            out.append(f"  - run {pt.run_id}: effect {_fmt(pt.effect)} (n={pt.n_markets}, events={pt.n_clusters})")
        out.append(f"  - compact: {h.id} {h.statement} | effect {_fmt(last.effect)} [{_fmt(last.ci_low)}, {_fmt(last.ci_high)}] "
                   f"({short}) | n={last.n_markets} events={last.n_clusters} runs={len(h.history)}")
    return out or ["- (no hypothesis cited)"]


def _knob_direction(old_k: dict[str, Any], new_k: dict[str, Any], knob: str) -> str:
    return "up" if float(new_k[knob]) > float(old_k[knob]) else "down"


def _declined_hits(fm: dict[str, Any], nb: Any, current_md: str, new_md: str | None) -> list[str]:
    """Knob changes that repeat a direction the owner declined within the last ``DECLINE_COOLDOWN_RUNS`` runs."""
    kd = fm.get("knob_declined") if isinstance(fm.get("knob_declined"), dict) else {}
    if not kd or not new_md:
        return []
    old_k, new_k = effective_knobs(current_md), effective_knobs(new_md)
    hits = []
    for knob in changed_knobs(current_md, new_md):
        d = kd.get(knob)
        if not isinstance(d, dict) or d.get("direction") != _knob_direction(old_k, new_k, knob):
            continue
        run = d.get("run")
        after = len(nb.runs) - nb.runs.index(run) - 1 if run in nb.runs else DECLINE_COOLDOWN_RUNS + 1
        if after <= DECLINE_COOLDOWN_RUNS:
            hits.append(f"{knob} {d.get('direction')} was declined by the owner (run {run}, {after} run(s) ago)")
    return hits


def _set_hypothesis_status(vault: ObsidianManager, ids: list[str], status: str, *, declined_at: str | None = None,
                           only_from: tuple[str, ...] | None = None) -> None:
    try:
        nb = vault.read_notebook()
        for h in nb.hypotheses:
            if h.id in ids and h.status != "dropped" and (only_from is None or h.status in only_from):
                h.status = status  # type: ignore[assignment]
                if declined_at:
                    h.owner_declined_at = declined_at
        vault.write_notebook(nb)
    except Exception:  # noqa: BLE001 - bookkeeping never blocks a vote
        log.exception("[PHASE 6] could not update hypothesis status")


def _on_decline(vault: ObsidianManager, prop: dict[str, Any], now: datetime) -> None:
    """No vote or expiry: cited hypotheses go back to watching (with the decline time); the knob direction is blocked."""
    _set_hypothesis_status(vault, list(prop.get("hypothesis_ids") or []), "watching", declined_at=now.isoformat())
    directions = prop.get("knob_directions") or {}
    if directions:
        fm = _directives_frontmatter(vault)
        kd = dict(fm.get("knob_declined")) if isinstance(fm.get("knob_declined"), dict) else {}
        for knob, direction in directions.items():
            kd[knob] = {"direction": direction, "run": prop.get("run_id")}
        vault.patch_directives_frontmatter({"knob_declined": kd})


def _clean_proposal(proposal: dict[str, Any] | None, rationale: str) -> dict[str, str] | None:
    """Overseer proposal fields, each cut at 600 chars; ``None`` when one has forbidden text (URL, override phrase)."""
    src = proposal if isinstance(proposal, dict) else {}
    out = {k: str(src.get(k) or "").strip()[:_PROPOSAL_FIELD_CHARS] for k in _PROPOSAL_FIELDS}
    out["why"] = out["why"] or rationale[:_PROPOSAL_FIELD_CHARS]
    out["what"] = out["what"] or "(see the changes below)"
    for k, text in out.items():
        for reason, pattern in OWNER_TEXT_FORBIDDEN_PATTERNS:
            if re.search(pattern, text, re.IGNORECASE):
                log.error("Proposal rejected: field %r has forbidden %s", k, reason)
                return None
    return out


def _write_directive_proposal(
    vault: ObsidianManager,
    parsed: dict[str, Any],
    current_md: str,
    stats_md: str,
    n_resolved: int,
    now: datetime,
    proposal: dict[str, Any] | None = None,
    hypothesis_ids: list[str] | None = None,
    trial_decisions: list[dict[str, Any]] | None = None,
    nb: Any = None,
    run_id: str | None = None,
    has_change: bool = True,
):
    """Validate like write_directives would, then write outbox/directive-v<N>.md (+ pending payload)."""
    from datetime import timedelta

    from obsidian_utils import DirectivesPayload

    ids = list(hypothesis_ids or [])
    try:
        new_md = DirectivesPayload.model_validate(parsed).new_directives_markdown
        base_version = vault.latest_directives_version()
        new_version = base_version + 1
        validate_directive_change(current_md, new_md, new_version)
        validate_directive_text(current_md, new_md)
    except (DirectiveBoundsError, ValueError) as exc:
        log.error("Directives rejected: %s - keeping prior directives (v%d)", exc,
                  ledger.current_directive_version(vault))
        return None
    except Exception as exc:  # noqa: BLE001 - pydantic ValidationError etc.
        log.error("Directives rejected: %s - keeping prior directives (v%d)", exc,
                  ledger.current_directive_version(vault))
        return None
    rationale = str(parsed.get("rationale") or "").strip()
    fields = _clean_proposal(proposal, rationale)
    if fields is None:
        return None
    nb = nb if nb is not None else vault.read_notebook()
    old_k, new_k = effective_knobs(current_md), effective_knobs(new_md)
    changed = changed_knobs(current_md, new_md)
    knob_lines = []
    for k in changed:
        b = BOUNDS[k]
        knob_lines.append(f"- {k}: {old_k[k]} -> {new_k[k]} (range {b['min']} to {b['max']})")
    old_a, new_a = dirs.agent_sections(current_md), dirs.agent_sections(new_md)
    section_lines = []
    for agent in sorted(set(old_a) | set(new_a)):
        if old_a.get(agent, "") == new_a.get(agent, ""):
            continue
        if not new_a.get(agent):
            section_lines.append(f"- Section for {agent}: removed")
        else:
            trial = "no A/B test" if agent == "post_mortem" else "A/B test: half of the markets get the new text until a later run promotes or drops it"
            section_lines.append(f"- Section for {agent}: {'changed' if old_a.get(agent) else 'new'} ({trial})")
            section_lines.append(f"  - new text: {new_a[agent][:300]}")
    trial_lines = []
    if trial_decisions:
        trial_lines = ["- Trial decisions: " + ", ".join(d["action"] + " " + d["agent"] for d in trial_decisions)]
    text_diff = _text_diff(current_md, new_md)
    changes = knob_lines + section_lines + trial_lines + ([text_diff] if text_diff else [])
    proposal_id = _new_proposal_id(vault, new_version, now)
    _supersede_open_proposals(vault, now)
    expires_at = now + timedelta(seconds=notify.directive_ttl_sec())
    body = (
        f"---\nproposal_id: {proposal_id}\nbase_version: {base_version}\nnew_version: {new_version}\n"
        f"created_at: {now.isoformat()}\nexpires_at: {expires_at.isoformat()}\n---\n\n"
        f"# Overseer directive proposal {proposal_id}\n\n"
        f"## What\n\n{fields['what']}\n\n"
        f"## Why\n\n{fields['why']}\n\n"
        f"## Evidence (Overseer)\n\n{fields['evidence'] or '(none given)'}\n\n"
        f"## Numbers from the data (computed by code)\n\n" + "\n".join(_numbers_lines(nb, ids)) + "\n\n"
        f"## Expected effect\n\n{fields['expected_effect'] or '(none given)'}\n\n"
        f"## How we'll know\n\n{fields['how_we_know'] or '(none given)'}\n\n"
        f"## Changes\n\n" + ("\n".join(changes) or "- (no change)") + "\n\n"
        f"Reply yes or no. Vote file: inbox/vote-{proposal_id}.json\n"
    )
    payload = {
        "proposal_id": proposal_id, "base_version": base_version, "new_version": new_version,
        "expires_at": expires_at.isoformat(), "parsed": parsed, "has_change": has_change,
        "hypothesis_ids": ids, "trial_decisions": list(trial_decisions or []), "run_id": run_id,
        "knob_directions": {k: _knob_direction(old_k, new_k, k) for k in changed},
        "meta": {"last_overseer_ledger_count": n_resolved, "last_overseer_at": now.isoformat()},
    }
    notify._write_json(_pending_dir(vault) / f"{proposal_id}.json", payload)
    path = notify.outbox_dir(vault) / f"{proposal_id}.md"
    path.write_text(body, encoding="utf-8")
    vault.patch_directives_frontmatter(payload["meta"])  # throttle the Overseer like an applied run
    return path


def process_directive_votes(vault: ObsidianManager, now: datetime | None = None) -> dict[str, int]:
    """Handle ``inbox/vote-directive-v<N>.json`` and expire unvoted proposals. Never raises per file.

    yes before expiry: re-validate against the CURRENT directives (rejected if the version moved) and
    apply through ``vault.write_directives``. no or expired: dropped. Offer votes (other id prefix)
    are left for ``p4_approval.process_inbox``.
    """
    now = now or datetime.now(timezone.utc)
    summary = {"applied": 0, "rejected": 0, "declined": 0, "expired": 0, "ignored": 0}
    inbox, outbox, pending = notify.inbox_dir(vault), notify.outbox_dir(vault), _pending_dir(vault)

    def finish(pid: str, outcome: str, vote_path=None) -> None:
        log.info("[PHASE 6] directive proposal %s: %s", pid, outcome)
        for p in (pending / f"{pid}.json", outbox / f"{pid}.md", vote_path):
            if p is not None and p.exists():
                notify.move_to_done(p)

    def load(pid: str) -> dict[str, Any] | None:
        return notify.read_json(pending / f"{pid}.json")

    def is_expired(prop: dict[str, Any]) -> bool:
        exp = notify.parse_ts(prop.get("expires_at"))
        return exp is not None and now > exp

    for vote_path in sorted(inbox.glob(f"vote-{notify.DIRECTIVE_ID_PREFIX}*.json")):
        try:
            vote = notify.read_json(vote_path) or {}
            pid = vote_path.stem[len("vote-"):]
            if not re.fullmatch(r"directive-v\d+(?:-[A-Za-z0-9]+)*", pid):
                summary["ignored"] += 1
                notify.move_to_done(vote_path)
                continue
            choice = str(vote.get("vote") or "").strip().lower()
            prop = load(pid)
            if prop is None or choice not in ("yes", "no"):
                log.warning("[PHASE 6] ignoring directive vote %s (unknown proposal or bad vote)", vote_path.name)
                summary["ignored"] += 1
                notify.move_to_done(vote_path)
                continue
            ids = list(prop.get("hypothesis_ids") or [])
            if is_expired(prop):
                _on_decline(vault, prop, now)
                finish(pid, "expired before vote - dropped", vote_path)
                summary["expired"] += 1
            elif choice == "no":
                _on_decline(vault, prop, now)
                finish(pid, "declined - dropped", vote_path)
                summary["declined"] += 1
            elif vault.latest_directives_version() != prop.get("base_version"):
                _set_hypothesis_status(vault, ids, "watching", only_from=("proposed",))
                finish(pid, f"rejected: directives moved from v{prop.get('base_version')} "
                            f"to v{vault.latest_directives_version()}", vote_path)
                summary["rejected"] += 1
            else:
                notes = ""
                if prop.get("trial_decisions"):  # first (same order as approval off); re-checked now: the floor must still hold
                    done, why = dirs.apply_trial_decisions(vault, prop["trial_decisions"], hypothesis_ids=ids)
                    for r in why:
                        log.warning("[PHASE 6] trial decision rejected on yes vote: %s", r)
                    notes = f"; trial decisions applied: {len(done)}" + (f", rejected: {'; '.join(why)}" if why else "")
                try:
                    if prop.get("has_change", True):
                        vault.write_directives(prop["parsed"])  # re-validates against the CURRENT (fresh) directives
                except VaultWriteError as exc:
                    _set_hypothesis_status(vault, ids, "watching", only_from=("proposed",))
                    finish(pid, f"rejected on re-validation: {exc.cause}{notes}", vote_path)
                    summary["rejected"] += 1
                    continue
                vault.patch_directives_frontmatter(prop.get("meta") or {})
                _set_hypothesis_status(vault, ids, "accepted", only_from=("proposed", "watching"))
                finish(pid, f"approved - applied as v{vault.latest_directives_version()}{notes}", vote_path)
                summary["applied"] += 1
        except Exception:  # noqa: BLE001 - one bad vote must not block the rest
            log.exception("[PHASE 6] failed processing %s", vote_path.name)

    for pend in sorted(pending.glob(f"{notify.DIRECTIVE_ID_PREFIX}v*.json")):  # unvoted, past expiry
        try:
            prop = notify.read_json(pend) or {}
            if is_expired(prop):
                _on_decline(vault, prop, now)
                finish(pend.stem, "expired with no vote - dropped")
                summary["expired"] += 1
        except Exception:  # noqa: BLE001
            log.exception("[PHASE 6] failed expiring %s", pend.name)
    return summary
