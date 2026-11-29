"""Parse filter threshold directives from active_directives.md."""

from __future__ import annotations

import difflib
import hashlib
import logging
import math
from datetime import datetime, timezone
import re
from typing import Any

import yaml

from config.overseer_knobs import CROSS_KNOB_RULES, KNOBS, LEGACY_KNOBS, knob_defaults
from config.trading_constants import (
    AGENT_SECTION_FORBIDDEN_PATTERNS,
    AGENT_SECTION_MAX_CHARS,
    AGENT_SECTIONS,
    BOUNDS,
    DIRECTIVE_TEXT_FORBIDDEN_PATTERNS,
    DIRECTIVE_TEXT_MAX_CHARS,
    DIRECTIVE_TEXT_MIN_SIMILARITY,
    DIRECTIVE_TEXT_RATIO_MIN_LEN,
    DIRECTIVE_TEXT_SECTIONS,
    FILTERS,
    KNOB_COOLDOWN_VERSIONS,
    MAX_KNOBS_CHANGED_PER_RUN,
)

log = logging.getLogger(__name__)

_FILTER_WEIGHTINGS_HEADER = "## Filter Weightings"


def parse_filters_block(markdown: str) -> dict[str, Any] | None:
    """Return the ``filters:`` mapping from the Filter Weightings yaml block, else ``None``."""
    header_idx = markdown.find(_FILTER_WEIGHTINGS_HEADER)
    if header_idx < 0:
        return None
    section = markdown[header_idx:]
    fence_match = re.search(r"```yaml\s*\n(.*?)```", section, re.DOTALL | re.IGNORECASE)
    if not fence_match:
        return None
    try:
        parsed = yaml.safe_load(fence_match.group(1))
    except yaml.YAMLError:
        return None
    if not isinstance(parsed, dict):
        return None
    filters = parsed.get("filters")
    return filters if isinstance(filters, dict) else None


def _coerce_override(key: str, value: Any, default: Any) -> Any:
    """Coerce ``value`` to the type of ``default``; raise ValueError if unusable."""
    if isinstance(value, bool) or isinstance(default, bool):
        if isinstance(default, bool) and isinstance(value, bool):
            return value
        raise ValueError("bool/non-bool mismatch")
    if isinstance(default, int):
        number = float(value)
        if not math.isfinite(number) or number != int(number):
            raise ValueError("not a finite integer")
        coerced: Any = int(number)
    elif isinstance(default, float):
        coerced = float(value)
        if not math.isfinite(coerced):
            raise ValueError("non-finite")
    else:
        return value
    if coerced < 0:
        raise ValueError("negative")
    return coerced


def extract_filter_directives(markdown: str) -> dict[str, Any]:
    """Return filter thresholds from the Filter Weightings YAML block.

    Falls back to ``config.trading_constants.FILTERS`` when the section or
    ``filters:`` mapping is missing or unparsable. Each override is coerced to
    the type of its default; invalid, negative, or non-finite values are
    dropped (and logged).
    """
    base = {**FILTERS, **knob_defaults()}
    if not markdown.strip():
        return base

    filters = parse_filters_block(markdown)
    if filters is None:
        return base

    merged = dict(base)
    for key, value in filters.items():
        if key in merged and value is not None:
            try:
                merged[key] = _coerce_override(key, value, base[key])
            except (TypeError, ValueError, OverflowError) as exc:
                log.warning("Dropping invalid filter override %s=%r: %s", key, value, exc)
    return merged


class DirectiveBoundsError(ValueError):
    """The proposed directives violate the Overseer guard-rails (BOUNDS, step, count, cooldown)."""


def _frontmatter(markdown: str) -> dict[str, Any]:
    from orchestrator.research import split_yaml_frontmatter_markdown

    try:
        return split_yaml_frontmatter_markdown(markdown)[0] if markdown.strip() else {}
    except ValueError:
        return {}


def directive_version(markdown: str) -> int:
    """Monotonic integer ``version`` from the frontmatter.

    Missing doc / missing key -> 0. A legacy non-integer value (the old ``"0.1-seed"``) migrates
    to 1.
    """
    fm = _frontmatter(markdown)
    raw = fm.get("version")
    if raw is None:
        return 0
    if isinstance(raw, bool):
        return 1
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and raw.strip().isdigit():
        return int(raw.strip())
    return 1


def effective_knobs(markdown: str) -> dict[str, float | int]:
    """Current value of every tunable knob (directive override, else the constant default)."""
    merged = extract_filter_directives(markdown)
    return {k: merged[k] for k in BOUNDS}


def changed_knobs(old_markdown: str, new_markdown: str) -> list[str]:
    old, new = effective_knobs(old_markdown), effective_knobs(new_markdown)
    return [k for k in BOUNDS if abs(float(new[k]) - float(old[k])) > 1e-12]


def validate_directive_change(old_markdown: str, new_markdown: str, new_version: int) -> list[str]:
    """Check ``new_markdown``'s ``filters:`` against ``old_markdown``; return the changed knobs.

    Raises :class:`DirectiveBoundsError` (the caller rejects the WHOLE document) on: an unknown
    key, a non-numeric / non-finite / non-integer-for-int value, a value outside ``BOUNDS``, a
    step above ``max_step_abs`` (else ``max_step_frac`` of the current value; frac int knobs may always move by 1), a broken cross-knob rule, more than
    ``MAX_KNOBS_CHANGED_PER_RUN`` knobs changed, or a knob changed less than
    ``KNOB_COOLDOWN_VERSIONS`` versions ago.
    """
    filters = parse_filters_block(new_markdown)
    if filters is None:
        raise DirectiveBoundsError("no parseable filters: block")
    unknown = sorted(str(k) for k in filters if k not in BOUNDS)
    if unknown:
        raise DirectiveBoundsError(f"unknown filter keys: {unknown}")
    old_eff = effective_knobs(old_markdown)
    for key, value in filters.items():
        if value is None:
            continue  # omitted knob == default; judged below via effective_knobs
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise DirectiveBoundsError(f"{key}={value!r} is not a finite number")
        if KNOBS[key].kind == "int" and value != int(value):
            raise DirectiveBoundsError(f"{key}={value!r} must be an integer")
        b = BOUNDS[key]
        if abs(float(value) - float(old_eff[key])) <= 1e-12:
            continue  # unchanged (e.g. an env default outside the range): not the Overseer's doing
        if not b["min"] <= value <= b["max"]:
            raise DirectiveBoundsError(f"{key}={value} outside [{b['min']}, {b['max']}]")

    old, new = effective_knobs(old_markdown), effective_knobs(new_markdown)
    changed: list[str] = []
    for key in BOUNDS:
        cur, nxt = float(old[key]), float(new[key])
        if abs(nxt - cur) <= 1e-12:
            continue
        changed.append(key)
        b = BOUNDS[key]
        if not b["min"] <= nxt <= b["max"]:
            raise DirectiveBoundsError(f"{key}={nxt} outside [{b['min']}, {b['max']}]")
        if b.get("max_step_abs") is not None:
            allowed = b["max_step_abs"] + 1e-9
            limit = f"{b['max_step_abs']}"
        else:
            allowed = b["max_step_frac"] * abs(cur) + 1e-9
            limit = f"{b['max_step_frac']:.0%} of current"
            if KNOBS[key].kind == "int":
                allowed = max(allowed, 1.0)
        if abs(nxt - cur) > allowed:
            raise DirectiveBoundsError(f"{key}: step {cur} -> {nxt} exceeds {limit}")
    for rule in CROSS_KNOB_RULES:
        problem = rule(new)
        if problem:
            raise DirectiveBoundsError(problem)
    if len(changed) > MAX_KNOBS_CHANGED_PER_RUN:
        raise DirectiveBoundsError(
            f"{len(changed)} knobs changed ({changed}); max {MAX_KNOBS_CHANGED_PER_RUN} per run"
        )
    last_changed = _frontmatter(old_markdown).get("knob_last_changed")
    last_changed = last_changed if isinstance(last_changed, dict) else {}
    for key in changed:
        try:
            at = int(last_changed.get(key))
        except (TypeError, ValueError):
            continue
        if new_version - at < KNOB_COOLDOWN_VERSIONS:
            raise DirectiveBoundsError(
                f"{key} changed at v{at}; cooldown is {KNOB_COOLDOWN_VERSIONS} versions "
                f"(earliest v{at + KNOB_COOLDOWN_VERSIONS})"
            )
    return changed


# ---------------------------------------------------------------------------
# Text sections: parsing, guard, rendering of the structured Overseer output
# ---------------------------------------------------------------------------

_AGENT_PREFIX = "Agent: "

_SECTION_KEYS = {
    "Research Protocol": "research_protocol",
    "Risk Constraints": "risk_constraints",
    "Output Requirements": "output_requirements",
}


def directive_sections(markdown: str) -> dict[str, str]:
    """Level-2 sections of the body, ``{header text: stripped content}`` (fence-aware).

    A ``## `` line inside a fenced code block is content, not a header.
    """
    from orchestrator.research import split_yaml_frontmatter_markdown

    try:
        body = split_yaml_frontmatter_markdown(markdown)[1] if markdown.strip() else ""
    except ValueError:
        return {}
    sections: dict[str, list[str]] = {}
    current: str | None = None
    in_fence = False
    for line in body.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
        if not in_fence and line.startswith("## "):
            current = line[3:].strip()
            sections[current] = []
        elif current is not None:
            sections[current].append(line)
    return {k: "\n".join(v).strip() for k, v in sections.items()}


def _headers_outside_fences(text: str) -> bool:
    in_fence = False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
        elif not in_fence and re.match(r"#{1,2}\s", line):
            return True
    return False


def validate_directive_text(old_markdown: str, new_markdown: str) -> None:
    """Deterministic guard for the free-text sections; raises :class:`DirectiveBoundsError`.

    Per text section: max length, no URL / prediction-market talk / instruction-override phrase,
    no level 1-2 header (it would break the document structure), and a bounded change versus the
    current section (difflib ratio; only for new sections longer than ``DIRECTIVE_TEXT_RATIO_MIN_LEN``).
    """
    old_s, new_s = directive_sections(old_markdown), directive_sections(new_markdown)
    extra = [
        k for k in new_s
        if k not in DIRECTIVE_TEXT_SECTIONS and not k.startswith("Filter Weightings") and not k.startswith(_AGENT_PREFIX)
    ]
    if extra:
        raise DirectiveBoundsError(f"unexpected sections (unchecked text): {extra}")
    _validate_agent_sections(old_s, new_s)
    for name in DIRECTIVE_TEXT_SECTIONS:
        new_t = new_s.get(name, "")
        old_t = old_s.get(name, "")
        if len(new_t) > DIRECTIVE_TEXT_MAX_CHARS:
            raise DirectiveBoundsError(f"text section '{name}': {len(new_t)} chars > {DIRECTIVE_TEXT_MAX_CHARS}")
        if _headers_outside_fences(new_t):
            raise DirectiveBoundsError(f"text section '{name}': contains a markdown header")
        for reason, pattern in DIRECTIVE_TEXT_FORBIDDEN_PATTERNS:
            # a phrase already present in the current section is grandfathered (older seeds say "system prompt")
            old_hits = {h.lower() for h in re.findall(pattern, old_t, re.IGNORECASE)}
            for m in re.finditer(pattern, new_t, re.IGNORECASE):
                if m.group(0).lower() not in old_hits:
                    raise DirectiveBoundsError(f"text section '{name}': forbidden {reason} ({m.group(0)!r})")
        if old_t and new_t != old_t and len(new_t) > DIRECTIVE_TEXT_RATIO_MIN_LEN:
            ratio = difflib.SequenceMatcher(None, old_t, new_t, autojunk=False).ratio()
            if ratio < DIRECTIVE_TEXT_MIN_SIMILARITY:
                raise DirectiveBoundsError(
                    f"text section '{name}': rewrite too large (similarity {ratio:.2f} < {DIRECTIVE_TEXT_MIN_SIMILARITY})"
                )


def _validate_agent_sections(old_s: dict[str, str], new_s: dict[str, str]) -> None:
    """``## Agent: <name>`` sections: known agent, max length, no header, no forbidden / sizing words."""
    for header, new_t in new_s.items():
        if not header.startswith(_AGENT_PREFIX):
            continue
        agent = header[len(_AGENT_PREFIX):].strip()
        if agent not in AGENT_SECTIONS:
            raise DirectiveBoundsError(f"agent section '{agent}': unknown agent (allowed: {sorted(AGENT_SECTIONS)})")
        old_t = old_s.get(header, "")
        if len(new_t) > AGENT_SECTION_MAX_CHARS:
            raise DirectiveBoundsError(f"agent section '{agent}': {len(new_t)} chars > {AGENT_SECTION_MAX_CHARS}")
        if _headers_outside_fences(new_t):
            raise DirectiveBoundsError(f"agent section '{agent}': contains a markdown header")
        for reason, pattern in AGENT_SECTION_FORBIDDEN_PATTERNS:
            old_hits = {h.lower() for h in re.findall(pattern, old_t, re.IGNORECASE)}
            for m in re.finditer(pattern, new_t, re.IGNORECASE):
                if m.group(0).lower() not in old_hits:
                    raise DirectiveBoundsError(f"agent section '{agent}': forbidden {reason} ({m.group(0)!r})")
        if old_t and new_t != old_t and len(new_t) > DIRECTIVE_TEXT_RATIO_MIN_LEN:  # no check when previously empty
            ratio = difflib.SequenceMatcher(None, old_t, new_t, autojunk=False).ratio()
            if ratio < DIRECTIVE_TEXT_MIN_SIMILARITY:
                raise DirectiveBoundsError(
                    f"agent section '{agent}': rewrite too large (similarity {ratio:.2f} < {DIRECTIVE_TEXT_MIN_SIMILARITY})"
                )


def agent_sections(text: str) -> dict[str, str]:
    """``{agent name: text}`` of the non-empty ``## Agent: <name>`` sections (``{}`` for an old file or junk text)."""
    return _parse_agent_sections(text)


def _parse_agent_sections(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for header, body in directive_sections(text or "").items():
        if header.startswith(_AGENT_PREFIX) and body:
            out[header[len(_AGENT_PREFIX):].strip()] = body
    return out


def agent_trials(text: str) -> dict[str, dict[str, Any]]:
    """Running A/B trials: ``{agent: {since_version, previous}}`` from the frontmatter (``{}`` for an old file)."""
    raw = _frontmatter(text or "").get("agent_trials")
    out: dict[str, dict[str, Any]] = {}
    if isinstance(raw, dict):
        for agent, t in raw.items():
            if agent in AGENT_SECTIONS and agent != "post_mortem" and isinstance(t, dict):
                try:
                    out[agent] = {"since_version": int(t.get("since_version")), "previous": str(t.get("previous") or "")}
                except (TypeError, ValueError):
                    continue
    return out


def trial_arm(agent: str, since_version: int, market_id: str) -> str:
    """``"new"`` or ``"old"``: parity of ``sha256("agent_trial:<agent>:<since_version>:<market_id>")``."""
    digest = hashlib.sha256(f"agent_trial:{agent}:{since_version}:{market_id}".encode()).hexdigest()
    return "new" if int(digest, 16) % 2 == 0 else "old"


def trial_arms(market_id: str, text: str, agents: tuple[str, ...] | None = None) -> dict[str, str]:
    """``{agent: arm}`` for every agent in trial (``{}`` when none: ledger rows then carry no ``agent_arms``).

    ``agents`` limits it to the sections that reach a stage (the quick stage only sees ``web_search``).
    """
    return {a: trial_arm(a, t["since_version"], market_id) for a, t in agent_trials(text).items()
            if agents is None or a in agents}


def agent_directive_for(agent: str, market_id: str, text: str) -> tuple[str | None, str | None]:
    """``(directive text | None, trial arm | None)`` for one section name (a key of ``AGENT_SECTIONS``).

    The arm is None outside a trial. In a trial the ``new`` arm gets the live section and the ``old`` arm the
    ``previous`` text (None when there was none).
    """
    current = agent_sections(text).get(agent)
    trial = agent_trials(text).get(agent)
    if trial is None:
        return current, None
    arm = trial_arm(agent, trial["since_version"], market_id)
    return (current if arm == "new" else (trial["previous"] or None)), arm


def validate_overseer_structure(parsed: Any) -> str | None:
    """Reason to reject the WHOLE Overseer output (fail safe), or None.

    Rejects a non-dict ``agent_sections`` / non-list ``trial_decisions``, and a trial decision that is not a dict
    with a known agent and a ``promote``/``drop`` action. (A decision for an agent with no running trial is a
    normal skip, handled by ``apply_trial_decisions``.)
    """
    if not isinstance(parsed, dict):
        return "output is not an object"
    sections = parsed.get("agent_sections")
    if sections is not None and not isinstance(sections, dict):
        return f"agent_sections must be an object, got {type(sections).__name__}"
    decisions = parsed.get("trial_decisions")
    if decisions is None:
        return None
    if not isinstance(decisions, list):
        return f"trial_decisions must be a list, got {type(decisions).__name__}"
    for i, d in enumerate(decisions):
        if not isinstance(d, dict):
            return f"trial decision {i} is not an object"
        if d.get("agent") not in AGENT_SECTIONS or d.get("agent") == "post_mortem":
            return f"trial decision {i}: unknown agent {d.get('agent')!r} (allowed: {sorted(set(AGENT_SECTIONS) - {'post_mortem'})})"
        if d.get("action") not in ("promote", "drop"):
            return f"trial decision {i}: unknown action {d.get('action')!r}"
    return None


def apply_trial_decisions(
    vault: Any, decisions: list[dict[str, Any]] | None, *, hypothesis_ids: list[str] | None = None,
    check_only: bool = False,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Apply Overseer ``trial_decisions`` ``[{agent, action: "promote"|"drop"}]``; returns ``(applied, rejected reasons)``.

    A decision needs a running trial for the agent and a non-dropped ``arm_compare`` hypothesis for that agent in
    the notebook that ``meets_floor`` (when ``hypothesis_ids`` is given, one of those cited ids). ``promote`` ends the
    trial and keeps the new text for all markets (no version bump); ``drop`` restores ``previous`` as a new version
    and ends the trial. Bad decisions are skipped, never raised. ``check_only`` validates without changing anything.
    """
    from orchestrator import notebook as nbk  # noqa: PLC0415 - notebook imports stats, avoid a load-time cycle

    applied: list[dict[str, Any]] = []
    rejected: list[str] = []
    nb = vault.read_notebook()
    for i, d in enumerate(decisions or []):
        agent = d.get("agent") if isinstance(d, dict) else None
        action = d.get("action") if isinstance(d, dict) else None
        tag = f"trial decision {i} ({agent}/{action})"
        text = vault.read_directives()
        trials = agent_trials(text)
        if action not in ("promote", "drop"):
            rejected.append(f"{tag}: unknown action")
        elif agent not in trials:
            rejected.append(f"{tag}: no running trial")
        elif not any(
            h.status != "dropped" and h.test.kind == "arm_compare" and h.test.agent == agent
            and (hypothesis_ids is None or h.id in hypothesis_ids) and nbk.meets_floor(h)
            for h in nb.hypotheses
        ):
            rejected.append(f"{tag}: no cited arm_compare hypothesis meets the floor")
        else:
            remaining = {a: t for a, t in trials.items() if a != agent}
            if check_only:  # validate only (a proposal waits for the owner's yes)
                pass
            elif action == "promote":
                vault.set_agent_trials(remaining)
            else:
                prev = trials[agent]["previous"]
                new_text = render_directives(text, filters={}, agent_sections={agent: prev or None})
                vault.write_directives(
                    {"new_directives_markdown": new_text, "rationale": f"trial dropped for {agent}: previous text restored"},
                    enforce_bounds=False, trials=remaining,
                )
            applied.append({"agent": agent, "action": action})
    return applied, rejected


def agent_directive_for_role(role: str, market_id: str, text: str) -> str | None:
    """The directive text for an agent role (``briefer``, ``web_extractor``...), None when it has no section."""
    for name, roles in AGENT_SECTIONS.items():
        if role in roles:
            return agent_directive_for(name, market_id, text)[0]
    return None


def directives_equivalent(old_markdown: str, new_markdown: str) -> bool:
    """Same knobs and same text sections (ignores frontmatter and layout)."""
    if changed_knobs(old_markdown, new_markdown):
        return False
    a, b = directive_sections(old_markdown), directive_sections(new_markdown)
    return all(a.get(n, "") == b.get(n, "") for n in DIRECTIVE_TEXT_SECTIONS) and agent_sections(
        old_markdown
    ) == agent_sections(new_markdown)


def render_directives(
    current_markdown: str,
    *,
    filters: dict[str, Any] | None,
    research_protocol: str | None = None,
    risk_constraints: str | None = None,
    output_requirements: str | None = None,
    agent_sections: dict[str, str | None] | None = None,
) -> str:
    """Render ``active_directives.md`` from the structured Overseer output.

    Knobs omitted from ``filters`` keep their current value; omitted (null) text sections keep the
    current text. Unknown filter keys are kept so the bounds check rejects them.
    """
    eff = effective_knobs(current_markdown)
    prev = parse_filters_block(current_markdown) or {}
    # Only the legacy knobs, knobs a directive already set, and knobs changed now are written: a D knob
    # that follows its env default must not be frozen into the file (the owner's env changes keep working).
    merged: dict[str, Any] = {k: eff[k] for k in LEGACY_KNOBS if k in eff}
    for k, v in prev.items():
        if v is not None and k in eff:
            merged[k] = eff[k]
    for k, v in (filters or {}).items():
        try:
            same = k in eff and v is not None and abs(float(v) - float(eff[k])) <= 1e-12
        except (TypeError, ValueError):
            same = False
        if k in merged or k not in eff or not same:
            merged[k] = v
    cur = directive_sections(current_markdown)
    texts = {
        "Research Protocol": research_protocol,
        "Risk Constraints": risk_constraints,
        "Output Requirements": output_requirements,
    }
    parts = ["# Active Directives"]
    for name in ("Research Protocol", "Filter Weightings", "Risk Constraints", "Output Requirements"):
        if name == "Filter Weightings":
            block = yaml.safe_dump({"filters": merged}, sort_keys=False, default_flow_style=False).rstrip()
            parts.append(f"## Filter Weightings\n\n```yaml\n{block}\n```")
            continue
        text = texts[name]
        text = cur.get(name, "") if text is None else str(text).strip()
        parts.append(f"## {name}\n\n{text}")
    merged_agents = _parse_agent_sections(current_markdown)
    for name, text in (agent_sections or {}).items():  # null / blank = remove the section; omitted keep the current
        if text is None or not str(text).strip():
            merged_agents.pop(name, None)
        else:
            merged_agents[name] = str(text).strip()
    for name, text in merged_agents.items():
        parts.append(f"## {_AGENT_PREFIX}{name}\n\n{text}")
    head = f"---\ntitle: Active Directives\nlast_updated: {datetime.now(timezone.utc).date().isoformat()}\n"
    pipeline = _frontmatter(current_markdown).get("research_pipeline")
    if pipeline:
        head += f"research_pipeline: {pipeline}\n"
    quick_stage = _frontmatter(current_markdown).get("quick_stage")
    if quick_stage:
        head += f"quick_stage: {quick_stage}\n"
    return head + "---\n\n" + "\n\n".join(parts) + "\n"


def normalize_overseer_output(parsed: dict[str, Any], current_markdown: str) -> dict[str, Any]:
    """Return ``parsed`` with ``new_directives_markdown`` set (rendered from the structured fields).

    A legacy reply that already carries ``new_directives_markdown`` is passed through untouched.
    Without either, ``parsed`` is returned as is and payload validation rejects it.
    """
    if not isinstance(parsed, dict):
        return parsed
    if isinstance(parsed.get("new_directives_markdown"), str) and parsed["new_directives_markdown"].strip():
        return parsed
    if not isinstance(parsed.get("filters"), dict):
        return parsed
    if parsed.get("agent_sections") is not None and not isinstance(parsed["agent_sections"], dict):
        raise ValueError("agent_sections must be an object")
    out = dict(parsed)
    out["new_directives_markdown"] = render_directives(
        current_markdown,
        filters=parsed["filters"],
        research_protocol=parsed.get("research_protocol"),
        risk_constraints=parsed.get("risk_constraints"),
        output_requirements=parsed.get("output_requirements"),
        agent_sections=parsed.get("agent_sections"),
    )
    return out


__all__ = [
    "agent_trials",
    "apply_trial_decisions",
    "trial_arm",
    "trial_arms",
    "agent_directive_for",
    "agent_directive_for_role",
    "agent_sections",
    "DirectiveBoundsError",
    "changed_knobs",
    "directive_sections",
    "directives_equivalent",
    "normalize_overseer_output",
    "render_directives",
    "validate_directive_text",
    "validate_overseer_structure",
    "directive_version",
    "effective_knobs",
    "extract_filter_directives",
    "parse_filters_block",
    "validate_directive_change",
]
