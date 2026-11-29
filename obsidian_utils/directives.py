"""Directives versioning, seeding and migration: a mixin for ObsidianManager."""

from __future__ import annotations

import logging
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from config.overseer_knobs import LEGACY_KNOBS
from config.trading_constants import (
    F_MAX,
    FILTERS,
    QUICK_STAGE,
    RESEARCH_PIPELINE,
)

from .schemas import DirectivesPayload, VaultWriteError, _atomic_write_text, _dump_frontmatter

log = logging.getLogger(__name__)

_DIRECTIVES_FILENAME = "active_directives.md"


class DirectivesMixin:
    """Live directives file plus its ``directives_history/`` archive."""

    _dirs: dict[str, Path]

    # -- directives versioning ----------------------------------------------

    def directives_history_dir(self) -> Path:
        return self._dirs["system"] / "directives_history"

    def latest_directives_version(self) -> int:
        """Highest version number seen in the live file or the history archive."""
        from orchestrator.directives import directive_version

        best = directive_version(self.read_directives())
        hist = self.directives_history_dir()
        if hist.is_dir():
            for path in hist.glob("v*.md"):
                m = re.fullmatch(r"v(\d+)\.md", path.name)
                if m:
                    best = max(best, int(m.group(1)))
        return best

    def read_directives_version(self, version: int) -> str | None:
        path = self.directives_history_dir() / f"v{int(version)}.md"
        return path.read_text(encoding="utf-8") if path.exists() else None

    def _install_directives(self, text: str, version: int) -> Path:
        """Atomically replace the live file (``.bak`` of the old one) and archive ``v{version}.md``."""
        dest = self._dirs["system"] / _DIRECTIVES_FILENAME
        if dest.exists():
            shutil.copy2(dest, dest.with_name(dest.name + ".bak"))
        hist = self.directives_history_dir()
        hist.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(hist / f"v{version}.md", text)
        _atomic_write_text(dest, text)
        return dest

    def _next_directives_version(self) -> int:
        return self.latest_directives_version() + 1

    def write_directives(
        self,
        payload: dict,
        *,
        enforce_bounds: bool = True,
        meta: dict[str, Any] | None = None,
        trials: dict[str, dict[str, Any]] | None = None,
    ) -> Path:
        """Validate an Overseer payload and install it as the next directives version.

        The Hub owns the bookkeeping frontmatter: ``version`` (monotonic int, previous + 1),
        ``knob_last_changed`` (knob -> version), ``last_overseer_*`` (carried over) and any
        ``meta`` fields; whatever the Overseer put in those keys is discarded. ``agent_trials`` is Hub-owned too:
        a changed ``## Agent:`` section (not ``post_mortem``) starts a trial (``since_version`` = this version,
        ``previous`` = the old text), a new text for an agent already in trial is rejected, running trials carry
        over, and a restore keeps the restored version's own trials. ``trials`` (a dict, possibly empty) overrides
        the computed value (used when a trial is dropped). The previous file is
        copied to ``.bak`` and the new one archived to ``directives_history/v{N}.md``.

        Raises
        ------
        VaultWriteError
            If the payload fails ``DirectivesPayload`` validation, or (``enforce_bounds``) the
            ``filters:`` change violates the guard-rails in ``config.trading_constants.BOUNDS``.
            In both cases nothing is written.
        """
        from orchestrator.directives import (
            DirectiveBoundsError,
            agent_sections,
            agent_trials,
            changed_knobs,
            normalize_overseer_output,
            validate_directive_change,
            validate_directive_text,
        )
        from orchestrator.research import split_yaml_frontmatter_markdown

        old = self.read_directives()
        try:
            validated = DirectivesPayload.model_validate(normalize_overseer_output(payload, old))
        except ValidationError as exc:
            raise VaultWriteError("__system__", exc) from exc

        new_version = self._next_directives_version()
        new_md = validated.new_directives_markdown
        try:
            if enforce_bounds:
                changed = validate_directive_change(old, new_md, new_version)
                validate_directive_text(old, new_md)
            else:
                changed = changed_knobs(old, new_md)
        except DirectiveBoundsError as exc:
            raise VaultWriteError("__system__", exc) from exc  # type: ignore[arg-type]

        fm, body = split_yaml_frontmatter_markdown(new_md)
        try:
            old_fm = split_yaml_frontmatter_markdown(old)[0] if old.strip() else {}
        except ValueError:
            old_fm = {}
        for key in ("restored_from", "restore_note", "migrated_from",
                    "last_overseer_ledger_count", "last_overseer_at", "knob_declined"):
            fm.pop(key, None)
        for key in ("research_pipeline", "quick_stage"):
            if key in old_fm:
                fm.setdefault(key, old_fm[key])
        for key in ("last_overseer_ledger_count", "last_overseer_at", "knob_declined"):
            if key in old_fm:
                fm[key] = old_fm[key]
        klc = old_fm.get("knob_last_changed")
        klc = dict(klc) if isinstance(klc, dict) else {}
        for key in changed:
            klc[key] = new_version
        fm["version"] = new_version
        fm["knob_last_changed"] = klc
        fm.update(meta or {})
        new_trials = self._next_agent_trials(old, new_md, new_version, fm, trials, agent_sections, agent_trials)
        if new_trials:
            fm["agent_trials"] = new_trials
        else:
            fm.pop("agent_trials", None)
        path = self._install_directives(_dump_frontmatter(fm, body) + "\n", new_version)
        if not fm.get("restored_from") and trials is None:
            running = agent_trials(old)
            self._add_trial_hypotheses([a for a in new_trials if a not in running], new_version)
        return path

    @staticmethod
    def _next_agent_trials(old, new_md, new_version, fm, explicit, agent_sections, agent_trials) -> dict[str, Any]:
        """Trials of the version being written (see ``write_directives``)."""
        from orchestrator.directives import DirectiveBoundsError  # noqa: PLC0415

        if explicit is not None:
            return {a: dict(t) for a, t in explicit.items()}
        if fm.get("restored_from"):  # the restored document's own trials, as archived
            return {a: dict(t) for a, t in agent_trials(_dump_frontmatter(fm, "x")).items()}
        running = agent_trials(old)
        old_s, new_s = agent_sections(old), agent_sections(new_md)
        out = {a: dict(t) for a, t in running.items()}
        for agent in sorted(set(old_s) | set(new_s)):
            if old_s.get(agent, "") == new_s.get(agent, "") or agent == "post_mortem":
                continue
            if agent in running:
                raise VaultWriteError("__system__", DirectiveBoundsError(  # type: ignore[arg-type]
                    f"agent section '{agent}': a trial is running (since v{running[agent]['since_version']}); "
                    "promote or drop it before a new text"))
            out[agent] = {"since_version": new_version, "previous": old_s.get(agent, "")}
        return out

    def _add_trial_hypotheses(self, agents: list[str], version: int) -> None:
        """Auto-add one ``arm_compare`` hypothesis per started trial (older ones for the agent are dropped)."""
        if not agents:
            return
        from orchestrator import notebook as nbk  # noqa: PLC0415
        from .schemas import Hypothesis, SliceSpec, TestSpec  # noqa: PLC0415

        nb = self.read_notebook()
        for agent in agents:
            for h in nb.hypotheses:
                if h.test.kind == "arm_compare" and h.test.agent == agent and h.status != "dropped":
                    h.status = "dropped"
                    h.notes.append(f"replaced by the trial of directives v{version}")
            nb.hypotheses.append(Hypothesis(
                id=nbk._next_id(nb),
                statement=f"The new {agent} directive (trial since v{version}) gives better forecasts than the previous text.",
                test=TestSpec(kind="arm_compare", agent=agent, slice=SliceSpec(scoring_group="full_research")),
                created_run=f"trial_v{version}",
            ))
        self.write_notebook(nb)

    def set_agent_trials(self, trials: dict[str, dict[str, Any]]) -> None:
        """Replace the live (and archived) ``agent_trials`` frontmatter without a version bump (a promote)."""
        from orchestrator.directives import directive_version  # noqa: PLC0415
        from orchestrator.research import split_yaml_frontmatter_markdown  # noqa: PLC0415

        dest = self._dirs["system"] / _DIRECTIVES_FILENAME
        text = dest.read_text(encoding="utf-8")
        fm, body = split_yaml_frontmatter_markdown(text)
        if trials:
            fm["agent_trials"] = trials
        else:
            fm.pop("agent_trials", None)
        out = _dump_frontmatter(fm, body) + "\n"
        _atomic_write_text(dest, out)
        version = directive_version(out)
        if (self.directives_history_dir() / f"v{version}.md").exists():
            _atomic_write_text(self.directives_history_dir() / f"v{version}.md", out)

    def patch_directives_frontmatter(self, updates: dict[str, Any]) -> None:
        """Merge ``updates`` into the live directives frontmatter (no version bump)."""
        from orchestrator.research import split_yaml_frontmatter_markdown

        dest = self._dirs["system"] / _DIRECTIVES_FILENAME
        fm, body = split_yaml_frontmatter_markdown(dest.read_text(encoding="utf-8"))
        fm.update(updates)
        _atomic_write_text(dest, _dump_frontmatter(fm, body) + "\n")

    def restore_directives(self, version: int, reason: str) -> int:
        """Reinstall archived ``v{version}`` as a NEW version; return the new version number.

        Bounds are not enforced (it is a known-good earlier document). The new frontmatter
        records ``restored_from`` and ``restore_note``; knobs that differ from the replaced
        document restart their cooldown.
        """
        text = self.read_directives_version(version)
        if text is None:
            raise FileNotFoundError(f"no archived directives v{version}")
        self.write_directives(
            {"new_directives_markdown": text, "rationale": reason},
            enforce_bounds=False,
            meta={"restored_from": int(version), "restore_note": reason},
        )
        return self.latest_directives_version()

    def read_directives(self) -> str:
        """Return the raw contents of ``active_directives.md``.

        Returns
        -------
        str
            Full file contents, or an empty string if the file does not exist.
        """
        directives_path = self._dirs["system"] / _DIRECTIVES_FILENAME
        if not directives_path.exists():
            return ""
        return directives_path.read_text(encoding="utf-8")

    def cold_start_protocol(self) -> bool:
        """Write a seed ``active_directives.md`` if the file is missing or empty.

        The seed file embeds the neutral defaults from
        ``config/trading_constants.py`` so the Deep Researcher has a
        functional baseline before the Overseer completes its first learning
        loop.

        Returns
        -------
        bool
            ``True`` if the seed was written, ``False`` if a non-empty
            directives file already exists.
        """
        directives_path = self._dirs["system"] / _DIRECTIVES_FILENAME
        if directives_path.exists() and directives_path.stat().st_size > 0:
            self._migrate_directives_version()
            self._migrate_research_pipeline()
            return False

        seed_content = _build_seed_directives()
        directives_path.parent.mkdir(parents=True, exist_ok=True)
        self._install_directives(seed_content, 1)
        return True

    def _migrate_research_pipeline(self) -> None:
        """Bump the directives version once when the research pipeline changes (a new Brier cohort).

        ``research_max_sample_spread`` changed meaning with ``crux_v1`` (the gap between the J1 and flipped
        J2 judges, not the spread of 3 samples), so scores before and after must not share a directives version.
        The knobs are untouched; the frontmatter records the pipeline and a note, and the old file is archived.
        """
        from orchestrator.research import split_yaml_frontmatter_markdown  # noqa: PLC0415

        text = self.read_directives()
        try:
            fm, _ = split_yaml_frontmatter_markdown(text)
        except ValueError:
            return
        if fm.get("research_pipeline") == RESEARCH_PIPELINE and fm.get("quick_stage") == QUICK_STAGE:
            return
        try:
            self.write_directives(
                {
                    "new_directives_markdown": text,
                    "rationale": f"Hub migration: research pipeline {RESEARCH_PIPELINE}, quick stage {QUICK_STAGE} (new scoring cohort; knobs unchanged).",
                },
                enforce_bounds=False,
                meta={
                    "research_pipeline": RESEARCH_PIPELINE,
                    "quick_stage": QUICK_STAGE,
                    "pipeline_note": (
                        f"{RESEARCH_PIPELINE}: research_max_sample_spread now bounds the gap between the "
                        "J1 (P(YES)) and flipped J2 (P(NO)) judges; "
                        f"{QUICK_STAGE}: the quick stage reads one recent-news pull, so research_max_quick_width "
                        "now bounds an evidence-backed range; version bumped once, knob values unchanged."
                    ),
                },
            )
        except Exception:  # noqa: BLE001 - a migration must never stop the daemon
            log.exception("could not stamp directives with research_pipeline=%s", RESEARCH_PIPELINE)

    def _migrate_directives_version(self) -> None:
        """Rewrite a legacy non-integer ``version`` (e.g. ``"0.1-seed"``) as integer 1."""
        from orchestrator.research import split_yaml_frontmatter_markdown

        text = self.read_directives()
        try:
            fm, body = split_yaml_frontmatter_markdown(text)
        except ValueError:
            return
        raw = fm.get("version")
        if isinstance(raw, int) and not isinstance(raw, bool):
            return
        fm["migrated_from"] = str(raw)
        fm["version"] = 1
        fm.setdefault("knob_last_changed", {})
        self._install_directives(_dump_frontmatter(fm, body) + "\n", 1)


# ---------------------------------------------------------------------------
# Cold Start seed builder (module-level helper, not part of public API)
# ---------------------------------------------------------------------------

def _build_seed_directives() -> str:
    """Return the full text of a seed ``active_directives.md``.

    Embeds live values from ``trading_constants`` so the document is always
    consistent with the rest of the configuration.
    """
    now_iso = datetime.now(tz=timezone.utc).isoformat()

    # Build a YAML-safe representation of the FILTERS dict
    filters_yaml_lines = "\n".join(
        f"  {key}: {FILTERS[key]}" for key in LEGACY_KNOBS
    )

    frontmatter_block = f"""\
---
version: 1
knob_last_changed: {{}}
seeded_at: "{now_iso}"
overseer_updated: false
research_pipeline: {RESEARCH_PIPELINE}
quick_stage: {QUICK_STAGE}
---"""

    body = f"""\
# Active Directives for the Deep Researcher

> **NOTE — COLD START SEED**
> This file was auto-generated by the Cold Start Protocol because no prior
> directives existed.  It will be overwritten the first time the Overseer
> completes a learning loop.

---

## Research Protocol

Apply this methodology to every market before forming `estimated_p`:

1. **Resolution first** — Work out exactly what resolves YES, which source
   decides, and whether YES is the event in the title or its inverse.
2. **Base Rate Anchoring** — Start from a calibrated base rate for the event
   class (e.g., incumbent re-election rates, historical merger completion
   rates) over the remaining window before adjusting for specific evidence.
3. **Verified Present Facts** — Adjust only for facts in the `research_bundle`
   that are dated and sourced.  Treat failed fetches as missing, not as evidence.
4. **Upcoming Catalysts** — Identify scheduled events (earnings, elections,
   regulatory decisions, economic releases) within the resolution window that
   could sharply shift the probability.
5. **Disconfirm** — Look for the strongest evidence against your leading view
   before you commit.  Inconclusive evidence means a wide range and
   `confidence: "low"`.

---

## Filter Weightings (Neutral Defaults)

The `filters:` block below is applied by Hub code and tuned only by the
Overseer within bounds.  It is not an input to your estimate.

```yaml
filters:
{filters_yaml_lines}
```

---

## Risk Constraints

Sizing is deterministic Hub code (`F_MAX` = `{F_MAX}`).  Do not factor position
size, liquidity or trading mode into `estimated_p`.

---

## Output Requirements

Follow the required output format exactly.  The document
frontmatter carries `market_id`, `estimated_p`, `p_low`, `p_high` and `error`:

```
---
market_id: "<id>"
estimated_p: <float between 0.0 and 1.0>
p_low: <float, <= estimated_p>
p_high: <float, >= estimated_p>
error: null
---

## Bull Thesis

<2-3 fact-backed bullets>

## Bear Thesis

<2-3 fact-backed bullets>

## Post-Mortem
```

Leave the `## Post-Mortem` section empty.  The Orchestrator will populate
it after the market resolves.

---

*This seed is active until the Overseer completes its first learning loop.*
"""

    return frontmatter_block + "\n\n" + body
