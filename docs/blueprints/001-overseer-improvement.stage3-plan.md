# 001 Stage 3 Implementation Plan: more power, used wisely

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

Status: **approved 2026-11-29, built 2026-11-29 (not yet deployed)**.

**Goal:** the Overseer can tune about 30 settings inside ranges the owner sets, studies the data in steps through a notebook of hypotheses whose numbers code computes, writes short per-agent directives that are A/B tested before they become the default, and sends every change as a plain-language proposal through the concierge with Yes/No.

**Architecture:** one settings registry replaces `BOUNDS`; a per-tick settings accessor feeds every reader that today uses a fixed constant (defaults equal today's values, so nothing changes until a vote). The Overseer runs as two calls (investigate, then decide) over a code-built digest and a code-maintained notebook. Per-agent sections live in the existing versioned directives file; a new section runs on half the markets until the Overseer promotes or drops it.

**Tech Stack:** Python 3.11, Pydantic models from `agent.yaml`, ObsidianManager vault writes, pytest. No new dependencies.

**Spec:** [001-overseer-improvement.md](001-overseer-improvement.md) stage 3 (tables A-E, sections 2-7, "Decided with you"). Base: stages 1 and 2 (commits e930f17, 689a71c): `scoring_group`, eras, `category_group`, cluster CIs, `price_watch.jsonl`.

**Commits:** project rule: no commit without the owner. Tasks end with a full-suite checkpoint, not a commit; the stage is committed once, after owner review.

## Owner decisions in this plan (please check)

1. **Ranges.** The table in Task 1 is my proposal for every setting: default (= today's value), allowed min-max, biggest step per change. You can change any row.
2. **Approval on by default.** From stage 3 `CONCIERGE_APPROVE_DIRECTIVES` defaults to on: every Overseer change waits for your Yes. You can still turn it off.
3. **Weekly rhythm.** The Overseer runs at least weekly (and sooner when 30 new markets resolve, as now). Weekly runs let the notebook build history; the code floor needs a hypothesis to be seen in 2 runs.
4. **Code floor:** a change must cite a hypothesis tracked in ≥ 2 runs with ≥ 8 independent events. Nothing else is fixed; the Overseer judges the rest.
5. **Budget and cost.** The Overseer may raise the research budget only when you set a monthly cost cap (`PMBOT_MONTHLY_COST_CAP_USD`). With no cap it can only lower it. Over the projected cap, code falls back to your env budget.
6. **Post-mortem section is not A/B tested** (there is no accuracy number for a post-mortem); it applies after your Yes like a setting.

## Global Constraints

- Owner-only, never in the registry, a test asserts it: `LAMBDA`, `PAPER_LAMBDA`, `MIN_EDGE`, `PAPER_MIN_EDGE`, `F_MAX`, `LIQ_FRAC`, the Kelly fraction, exposure caps, `CONFIDENCE_WEIGHTS`, `PAPER_TRADE_MODE`, approval flags, `MAX_KNOBS_CHANGED_PER_RUN`, `KNOB_COOLDOWN_VERSIONS`, `AUTO_REVERT_*`, the notebook floor constants.
- Price-blind: no model input gains `q`, odds or market-price talk. Agent sections pass the existing `FORBIDDEN_PATTERNS` plus sizing words (`kelly`, `stake`, `bet size`, `position size`, `bankroll`).
- Defaults equal today's behaviour: a directives file written before stage 3 must give byte-identical decisions (no directives version bump).
- `MAX_KNOBS_CHANGED_PER_RUN` 2 and `KNOB_COOLDOWN_VERSIONS` 3 stay.
- Unknown knob or section raises / rejects the whole Overseer output (fail safe, never silently).
- Auto-revert keeps using resolved results only.
- Tests never touch the network; patch the defining submodule.
- Before editing, run `graphify query "<question>"`; after, `graphify update .`.

## Review Focus

- **Old directives file** (no new knobs, no agent sections): every knob reads its default, every `agent_directive` is null, no version bump. Test in Task 2 and Task 9.
- **Env set explicitly** for a value that is now a knob (`PMBOT_JUDGE_MODEL_ALT_SHARE`, budgets): env is the default, a directive value overrides it, and the log says which won. Test in Task 5.
- **Vote arrives after the directives moved on** (another proposal applied, or an auto-revert): rejected as today, and the cited hypotheses stay `watching`. Test in Task 11.
- **Discord length:** a proposal with 2 knobs, 2 sections and 3 hypotheses renders under 1900 chars with nothing cut mid-number. Test in Task 11.
- **Market researched twice during a trial** can land in different arms if the section changed version; each research row records its own arm. Test in Task 10.

---

### Task 1: Settings registry and validation

**Files:**
- Create: `config/overseer_knobs.py`
- Modify: `config/trading_constants.py` (`BOUNDS` becomes `from config.overseer_knobs import BOUNDS`), `orchestrator/directives.py:140-199` (`validate_directive_change`), `orchestrator/directives.py:72` (`extract_filter_directives`)
- Test: `tests/orchestrator/test_overseer_knobs.py`

**Interfaces:**
- Produces: `Knob` (frozen dataclass: `name: str, group: Literal["A","B","C","D","E"], kind: Literal["float","int"], default: float|int, min: float|int, max: float|int, max_step_frac: float|None, max_step_abs: float|None, note: str`); `KNOBS: dict[str, Knob]`; `BOUNDS: dict[str, dict]` (same shape as today, derived); `knob_defaults() -> dict[str, float|int]`; `CROSS_KNOB_RULES: list[Callable[[dict], str|None]]` (returns an error text or None).
- `extract_filter_directives(text)` returns every registry knob (default when absent), as today for the old 7.

Registry (default = today's value; step: `abs` absolute, `frac` fraction of current):

| Knob | Group | Default | Min-Max | Step | Read today at |
|---|---|---|---|---|---|
| `queue_weight_soon` | A | 1.0 | 0-1 | abs 0.25 | p3_queue.py:57 |
| `queue_weight_quiet` | A | 0.0 | 0-1 | abs 0.25 | p3_queue.py:57 |
| `queue_weight_size` | A | 0.0 | 0-1 | abs 0.25 | p3_queue.py:57 |
| `category_weight_<g>` ×9 | A | 1.0 | 0.25-2.0 | abs 0.25 | (new) |
| `concentrated_top1_supply` | A | 0.25 | 0.15-0.50 | abs 0.05 | gate.py:114 |
| `concentrated_top3_supply` | A | 0.50 | 0.35-0.80 | abs 0.05 | gate.py:114 |
| `suspicious_move` | A | 0.15 | 0.10-0.30 | abs 0.03 | gate.py:108 |
| `wide_spread_max` | A | 0.08 | 0.04-0.15 | abs 0.02 | gate.py:120 |
| `ramp_thin_move` | A | 0.25 | 0.15-0.40 | abs 0.05 | gate.py:131 |
| `wallet_dominated_top1` | A | 0.60 | 0.40-0.85 | abs 0.05 | gate.py:140 |
| `gate_min_q`, `gate_max_q`, `min_/max_days_to_resolution` | A | as now | as now | frac 0.15 | unchanged |
| `max_gate_fails` | A | 6 | 3-12 | abs 1 | gate.py:33 |
| `triage_recheck_days` (0 = never) | A | 0 | 0-90 | abs 30 | p2_routing.py:231 |
| `research_max_q_gap` | B | 0.40 | 0.20-0.45 | frac 0.15 | unchanged |
| `extreme_q_band` | B | 0.15 | 0.05-0.25 | abs 0.05 | (new) |
| `extreme_max_gap` | B | 0.40 | 0.10-0.45 | abs 0.05 | (new) |
| `research_thin_evidence_max_gap` | B | 0.15 | 0.08-0.30 | abs 0.03 | p3_full.py:295 |
| `research_max_sample_spread`, `research_max_quick_width` | B | as now | as now | frac 0.15 | unchanged |
| `conf_low_spread` | B | 0.10 | 0.06-0.15 | abs 0.02 | trading_constants.py:224 |
| `conf_low_official_share` | B | 0.20 | 0.10-0.35 | abs 0.05 | :225 |
| `conf_high_official_share` | B | 0.40 | 0.30-0.60 | abs 0.05 | :226 |
| `conf_high_spread` | B | 0.05 | 0.03-0.08 | abs 0.01 | :227 |
| `conf_high_max_unanswered` | B | 1 | 0-3 | abs 1 | :228 |
| `crux_count_full_max` | C | 8 | 6-10 | abs 1 | trading_constants.py:172 |
| `research_max_web_calls` | C | 12 | 8-20 | abs 2 | :166 |
| `gap_max_queries` | C | 3 | 1-5 | abs 1 | :170 |
| `research_min_ttl_hours` | C | 48 | 24-168 | abs 24 | :34 |
| `research_refresh_price_move` | C | 0.08 | 0.04-0.15 | abs 0.02 | :33 |
| `evidence_stale_days` | C | 180 | 14-365 | frac 0.5 | :199 |
| `judge_share_deepseek` | D | env 0.6 | 0.2-0.8 | abs 0.1 | config.py:165 |
| `judge_share_sonnet` | D | env 0.3 | 0.0-0.5 | abs 0.1 | config.py:167 |
| `quick_research_budget` | D | env 8 | 4-24 | abs 2 | config.py:55 |
| `full_research_budget` | D | env 3 | 1-12 | abs 1 | config.py:57 |
| `shadow_rate`, `triage_shadow_rate` | D | 0.10 | 0.05-0.30 | abs 0.05 | trading_constants.py:53/57 |
| `price_watch_big_move` | E | 0.15 | 0.08-0.30 | abs 0.03 | trading_constants.py:73 |

Cross-knob rules: `judge_share_deepseek + judge_share_sonnet <= 1`; `gate_min_q < gate_max_q`; `min_days < max_days`; `conf_high_spread <= conf_low_spread`; `conf_low_official_share <= conf_high_official_share`; the three queue weights not all 0.

- [ ] **Step 1: Write the failing tests** — `test_registry_defaults_equal_constants` (each default equals the constant it replaces), `test_owner_only_names_absent` (none of the Global Constraints names in `KNOBS`), `test_bounds_shape_backcompat` (old 7 keys keep min/max/max_step_frac), `test_abs_step_enforced` (`suspicious_move` 0.15→0.20 rejected, →0.18 accepted), `test_int_knob_step` (`max_gate_fails` 6→8 rejected), `test_cross_rule_judge_shares` (0.7+0.4 rejected), `test_extract_defaults_when_absent` (old directives text → all defaults).
- [ ] **Step 2:** run `python3 -m pytest tests/orchestrator/test_overseer_knobs.py -q`; expect import failure.
- [ ] **Step 3: Implement** the registry; `validate_directive_change` uses `max_step_abs` when set else `max_step_frac`, then runs `CROSS_KNOB_RULES` on the merged values; D-group defaults read the env getters in `orchestrator/config.py` at call time.
- [ ] **Step 4:** run the new tests plus `tests/orchestrator/test_learning_loop.py`; expect PASS.

### Task 2: Per-tick settings accessor

**Files:**
- Create: `orchestrator/knobs.py`
- Modify: `orchestrator/loop.py` (call `knobs.refresh(vault)` at the start of `run_pipeline_tick`), `tests/orchestrator/conftest.py` (autouse reset)
- Test: `tests/orchestrator/test_knobs_runtime.py`

**Interfaces:**
- Consumes: `extract_filter_directives`, `knob_defaults` (Task 1).
- Produces: `refresh(vault) -> dict[str, float|int]`, `get(name: str) -> float|int` (unknown name raises `KeyError`; before any refresh returns the default), `snapshot() -> dict`, `override(values: dict)` context manager for tests.

- [ ] **Step 1: Tests** — `test_get_default_before_refresh`, `test_refresh_reads_directives`, `test_unknown_knob_raises`, `test_override_restores`, `test_old_directives_no_version_bump` (refresh on a pre-stage-3 directives file leaves `latest_directives_version` unchanged).
- [ ] **Step 2-4:** fail, implement (module-level dict, replaced atomically on refresh), pass.

### Task 3: Wire group A (which markets we look at)

**Files:**
- Modify: `orchestrator/phases/p3_queue.py:57-61,120` (priority score + category weight), `orchestrator/gate.py:33,108-152` (thresholds from `knobs.get`), `orchestrator/phases/p2_routing.py:231` (triage recheck)
- Test: `tests/orchestrator/test_knobs_group_a.py`

**Interfaces:**
- Consumes: `knobs.get` (Task 2), `category_group` on rows (stage 1).
- Produces: `p3_queue.priority_score(row: dict, k: dict) -> float` = `category_weight_<g> * (w_soon*soon + w_quiet*quiet + w_size*size)` with `soon = 1 - days/max_days` clipped to [0,1], `quiet` = gate `confidence_multiplier` normalised to [0,1], `size` = potential max stake / `F_MAX` bankroll cap clipped to [0,1]; sort descending, tie by `end_date` then `market_id`. Triage verdict gets `checked_at` (UTC ISO) when written.

- [ ] **Step 1: Tests** — `test_default_order_unchanged` (defaults give exactly today's order on a 10-row fixture), `test_category_weight_moves_rank`, `test_gate_threshold_from_knob` (`concentrated_top1_supply` 0.30 lets a 0.27 market pass), `test_max_gate_fails_knob`, `test_triage_recheck_off_by_default`, `test_triage_recheck_after_days` (verdict older than N days → triage called again; missing `checked_at` counts as old only when N > 0).
- [ ] **Step 2-4:** fail, implement, pass; run `tests/orchestrator` fully as a checkpoint.

### Task 4: Wire group B (when to trust a disagreement)

**Files:**
- Modify: `orchestrator/phases/p3_full.py:278-315` (new skip `extreme_disagreement`, thin-evidence knob), `orchestrator/confidence.py:11-84` (thresholds from knobs), `orchestrator/ledger.py` (`decision_kind` maps the new reason to `full`)
- Test: `tests/orchestrator/test_knobs_group_b.py`

**Interfaces:**
- Produces: `research_skip` reason `extreme_disagreement` when `q < extreme_q_band or q > 1 - extreme_q_band` and `abs(p - q) > extreme_max_gap`; checked after `probable_misread` so defaults (0.40 = `research_max_q_gap`) never fire it.

- [ ] **Step 1: Tests** — `test_extreme_guard_off_at_defaults`, `test_extreme_guard_fires` (q 0.08, p 0.40, band 0.15, gap 0.25 → skip), `test_confidence_thresholds_from_knobs` (spread 0.09 is low only when `conf_low_spread` 0.08), `test_confidence_defaults_unchanged` (existing confidence tests' cases give the same levels).
- [ ] **Step 2-4:** fail, implement, pass.

### Task 5: Wire groups C, D, E (depth, models, spending, price watch)

**Files:**
- Modify: `orchestrator/phases/p3_research.py:93,491,752` (crux max, web calls, gap queries), `orchestrator/phases/research_state.py:24-77` (TTL, refresh move), `orchestrator/evidence.py:600-678` (stale days), `orchestrator/evidence.py:92-106` (judge shares), `orchestrator/evidence.py:79` and `orchestrator/phases/p2_routing.py:49` (shadow rates), `orchestrator/config.py:106-113` (budgets), `orchestrator/price_watch.py:197` (big move)
- Create: `orchestrator/cost_cap.py`
- Test: `tests/orchestrator/test_knobs_group_cde.py`

**Interfaces:**
- Produces: `cost_cap.month_to_date_usd(vault, now) -> float` (sum of `cost_usd` in `llm_usage.jsonl` for the UTC month; null costs count 0 and are counted in a `price_missing` counter), `cost_cap.effective_budget(name: Literal["quick","full"], vault, now) -> int`: knob value, but never above the env default when `PMBOT_MONTHLY_COST_CAP_USD` is unset, and the env default when `month_to_date / day_of_month * days_in_month > cap`. One INFO line per tick with the budget used and why.

- [ ] **Step 1: Tests** — `test_defaults_unchanged_cde` (each reader gives today's value), `test_judge_share_knob_overrides_env` (+ log names the winner), `test_budget_no_cap_cannot_raise`, `test_budget_over_projected_cap_falls_back`, `test_budget_under_cap_uses_knob`, `test_stale_days_knob`, `test_big_move_knob`.
- [ ] **Step 2-4:** fail, implement, pass; full suite checkpoint.

### Task 6: Notebook store and the fixed test menu

**Files:**
- Create: `orchestrator/notebook.py`, `obsidian_utils/notebook.py` (mixin: `read_notebook()`, `write_notebook(payload)`, file `Vault/00_System/overseer_notebook.json`, atomic)
- Modify: `obsidian_utils/schemas.py` (models), `obsidian_utils/manager.py` (mixin)
- Test: `tests/orchestrator/test_notebook.py`

**Interfaces:**
- Produces (Pydantic, in `schemas.py`):
  - `SliceSpec(scoring_group: str|None, category_group: str|None, q_low: float|None, q_high: float|None, era: Literal["current","all"]="current", confidence_level: str|None, judge_model_arm: str|None, evidence_source: str|None, reason: str|None)`
  - `TestSpec(kind: Literal["model_vs_market","slice_vs_rest","pw_toward","pw_big_move","arm_compare"], slice: SliceSpec, checkpoint: Literal["1d","3d","7d","14d","pre_end"]|None, agent: str|None)`
  - `EvidencePoint(run_id: str, run_at: str, n_markets: int, n_clusters: int, effect: float|None, ci_low: float|None, ci_high: float|None)`
  - `Hypothesis(id: str, statement: str (≤300 chars), test: TestSpec, status: Literal["watching","proposed","accepted","declined","dropped"], created_run: str, history: list[EvidencePoint], owner_declined_at: str|None)`
  - `Notebook(hypotheses: list[Hypothesis], runs: list[str])`
- `notebook.evaluate(test: TestSpec, rows, pw_rows) -> EvidencePoint` (pure; reuses `stats.groups` scoring, `calc` cluster bootstrap and `stats.price_watch` helpers; `slice_vs_rest` = slice diff minus complement diff; `arm_compare` = Brier(p)-Brier(q) of arm `new` minus arm `old`, falls back to `pw_toward` 7d when < 8 clusters resolved).
- `notebook.update_all(nb, rows, pw_rows, run_id, now) -> Notebook` appends one point per non-dropped hypothesis.
- `notebook.apply_updates(nb, updates: list[dict], run_id) -> tuple[Notebook, list[str]]` ops `add` (statement + test), `drop` (id), `note` (id + text ≤300); returns rejected-op reasons; max 20 non-dropped hypotheses; statements pass the directive text forbidden patterns.
- `notebook.meets_floor(h: Hypothesis) -> bool`: `len(history) >= NOTEBOOK_MIN_RUNS` (2) and latest `n_clusters >= NOTEBOOK_MIN_CLUSTERS` (8). Constants in `orchestrator/notebook.py`.

- [ ] **Step 1: Tests** — each test kind on hand-built rows (effect and CI match a hand calculation), `test_slice_filters` (every SliceSpec field narrows), `test_update_appends_point`, `test_floor_needs_two_runs`, `test_floor_needs_clusters`, `test_max_active`, `test_forbidden_statement_rejected`, `test_roundtrip_vault`.
- [ ] **Step 2-4:** fail, implement, pass.

### Task 7: Digest and details builders

**Files:**
- Create: `orchestrator/overseer_digest.py`
- Test: `tests/orchestrator/test_overseer_digest.py`

**Interfaces:**
- Consumes: `notebook.evaluate`, `SliceSpec`, `TestSpec` (Task 6), `knobs.snapshot()` (Task 2).
- Produces:
  - `build_digest(rows, pw_rows, nb: Notebook, now) -> dict` with keys `coverage` (counts per scoring group, resolved, price-watch rows), `patterns` (≤15, ranked by `abs(effect)/(ci_high-ci_low)`, only `n_clusters >= 5`; each carries its ready `test` dict so the Overseer can adopt it as a hypothesis), `notebook` (id, statement, status, last 3 points, `meets_floor`). Candidate slices: each `category_group`; q bands [0,0.15), [0.15,0.35), [0.35,0.65), [0.65,0.85), [0.85,1]; each `confidence_level`; each `judge_model_arm`; each `gate_reject:<reason>` and `triage_reject` for `pw_big_move`; `full_research` for `pw_toward` 3d/7d. Current era and all eras. Size target ≤ 12 KB.
  - `build_details(requests: list[dict], rows, pw_rows, vault, stats_md: str) -> dict`: per requested slice (≤5) its per-market list (title, `category_group`, p, q, outcome, 7d `toward`, `failure_class`; ≤ 25 markets, newest first) and ≤ 3 post-mortem excerpts (≤ 2 KB each); per requested stats section name (≤4) the section text from `stats_md`. Size cap 60 KB with a WARNING naming what was cut.

- [ ] **Step 1: Tests** — `test_digest_ranks_by_signal_to_noise`, `test_digest_skips_small_clusters`, `test_digest_size_cap`, `test_digest_patterns_carry_valid_test` (each validates as `TestSpec`), `test_details_caps_and_warning`, `test_details_unknown_section_ignored_with_note`.
- [ ] **Step 2-4:** fail, implement, pass.

### Task 8: Two-step Overseer and the weekly rhythm

**Files:**
- Create: `agents_blueprint/overseer_investigator/AGENTS.md`, `agents_blueprint/overseer_investigator/agent.yaml`
- Modify: `orchestrator/phases/p6_overseer.py:178-270`, `agents_blueprint/overseer/AGENTS.md`, `agents_blueprint/overseer/agent.yaml`, `config/models.yaml` (role `overseer_investigator` = same provider/model as `overseer`), `orchestrator/runner_stubs.py` (stub responses), `config/trading_constants.py` (`OVERSEER_MAX_INTERVAL_SEC = 604800`)
- Test: `tests/orchestrator/test_overseer_two_step.py`, update `tests/orchestrator/test_learning_loop.py`

**Interfaces:**
- Consumes: Tasks 6-7.
- `overseer_investigator` input: `digest: dict, notebook: dict, bounds: list[dict], current_directives: string, resolved_by_kind: dict`; output: `investigate: list[dict]` (≤5 `{slice, why}`), `stats_sections: list[str]` (≤4), `notebook_updates: list[dict]`, `error: string | null`.
- `overseer` (decide) input: `digest, notebook, details: dict, bounds, current_directives, resolved_by_kind, failure_class_counts, post_mortems`; output: `filters: dict, research_protocol, risk_constraints, output_requirements: string|null, agent_sections: dict, trial_decisions: list[dict], hypothesis_ids: list[str], notebook_updates: list[dict], proposal: dict, rationale: string, error: string|null`. (`agent_sections`/`trial_decisions` are consumed in Tasks 9-10, `proposal` in Task 11; this task passes them through.)
- Flow per run: `update_all` → apply investigator `notebook_updates` → `build_details` → decide → apply decide `notebook_updates` → **floor gate**: if any knob or section changed and no cited id `meets_floor`, drop the changes (keep notebook updates), log WARNING and ledger nothing → existing write/proposal path. `stats_md` no longer goes whole into the prompt; it is reachable through `stats_sections`.
- Trigger: min interval 24 h (unchanged); run when new unique resolved ≥ `OVERSEER_MIN_NEW_RESOLVED` **or** ≥ `OVERSEER_MAX_INTERVAL_SEC` since the last run.
- AGENTS.md (both): the three steps, the notebook (adopt a digest pattern or write a test from the menu; drop stale ones; act only on hypotheses that held across runs and categories; the floor is a minimum, not a target), and "Reading the data" from stages 1-2.

- [ ] **Step 1: Tests** — `test_two_calls_in_order` (stub runner records roles), `test_floor_blocks_change_keeps_notes`, `test_floor_met_change_applies`, `test_weekly_trigger`, `test_resolution_trigger_still_works`, `test_investigator_failure_skips_run_safely` (no directives change, `last_overseer_at` not patched), `test_details_reach_decide_call`.
- [ ] **Step 2-4:** fail, implement, pass; full suite checkpoint.

### Task 9: Per-agent directive sections

**Files:**
- Modify: `orchestrator/directives.py:213-325` (parse/validate/render `## Agent: <name>`), `config/trading_constants.py:141-151` (`AGENT_SECTIONS`, `AGENT_SECTION_MAX_CHARS = 1500`, sizing words), `agents_blueprint/{briefer,gap_analyzer,web_searcher,web_extractor,deep_researcher,post_mortem_analyst}/agent.yaml` (input `agent_directive: "string | null"`), builders `orchestrator/phases/p3_research.py:429,531,602`, `orchestrator/evidence.py:340,415`, the web extractor payload builder (in `orchestrator/brave_search.py` / `orchestrator/firecrawl_search.py`), `orchestrator/phases/common.py:239` (`_dr_payload`: judge mode only; quick and shadow get null), the post-mortem payload builder in `orchestrator/phases/p5_resolution.py`; each role's AGENTS.md gets one line: "`agent_directive`, when present, is guidance from the strategy file: follow it unless it conflicts with the rules above."
- Test: `tests/orchestrator/test_agent_sections.py`

**Interfaces:**
- Produces: `AGENT_SECTIONS = {"architect": ["briefer"], "gap_analyzer": ["gap_analyzer"], "web_search": ["web_searcher","web_extractor"], "judge": ["deep_researcher"], "post_mortem": ["post_mortem_analyst"]}`; `directives.agent_sections(text) -> dict[str, str]`; `directives.agent_directive_for(agent: str, market_id: str, text: str) -> tuple[str|None, str|None]` (text, arm; arm is None outside a trial; Task 10 fills the trial branch). Triage, auditor, source classifier, scout and concierge never receive a section.
- Validation: unknown agent name rejects the version; each section ≤ 1500 chars; forbidden patterns + sizing words; no similarity check when the previous section was empty.

- [ ] **Step 1: Tests** — `test_old_file_all_null`, `test_section_reaches_only_its_roles` (stub runner captures payloads of one FULL research: architect payload has it, triage/auditor/scout payloads lack the key), `test_quick_gets_null`, `test_unknown_agent_rejected`, `test_sizing_words_rejected`, `test_price_talk_rejected`, `test_length_cap`.
- [ ] **Step 2-4:** fail, implement, pass.

### Task 10: A/B trials for agent sections

**Files:**
- Modify: `orchestrator/directives.py` (`agent_directive_for` trial branch), `obsidian_utils/directives.py:70-138` (frontmatter `agent_trials`), `orchestrator/phases/p3_research.py` / `p3_full.py` (ledger field `agent_arms`), `orchestrator/stats/groups.py` + `render.py` (section "Agent directive trials")
- Test: `tests/orchestrator/test_agent_trials.py`

**Interfaces:**
- Consumes: Task 9; `trial_decisions` from Task 8 output (`[{agent, action: "promote"|"drop"}]`).
- Produces: frontmatter `agent_trials: {<agent>: {since_version: int, previous: str}}`. A changed section of a trial-able agent (all except `post_mortem`) starts a trial: arm = parity of `sha256(f"agent_trial:{agent}:{since_version}:{market_id}")`, `new` gets the new text, `old` gets `previous`. One trial per agent: a new text for an agent in trial is rejected. `promote` removes the trial (new text for all); `drop` restores `previous` and removes the trial; both need a cited hypothesis of kind `arm_compare` that `meets_floor` (code auto-adds that hypothesis when a trial starts). Ledger: research rows carry `agent_arms: {agent: arm}`.
- Stats: per agent in trial, n and Brier(p)-Brier(q) per arm (resolved) and 7d `toward` per arm (price watch), cluster CIs.

- [ ] **Step 1: Tests** — `test_trial_splits_half` (≈50% of 400 ids, ±8%), `test_arm_recorded_per_row`, `test_rerun_new_version_new_arm`, `test_second_text_during_trial_rejected`, `test_promote_and_drop`, `test_post_mortem_no_trial`, `test_trial_auto_hypothesis`, `test_trial_stats_section`.
- [ ] **Step 2-4:** fail, implement, pass; full suite checkpoint.

### Task 11: Proposals written by the Overseer, sent by the concierge

**Files:**
- Modify: `orchestrator/phases/p6_overseer.py:304-429` (`_write_directive_proposal`, `process_directive_votes`), `orchestrator/notify.py:46-54` (approval default on), `orchestrator/discord_bot.py:312-316,378-406` (render, Q&A context), `agents_blueprint/concierge/AGENTS.md` (Q&A about proposals), `deploy/pmbot.env.example`
- Test: `tests/orchestrator/test_proposals.py`, update `tests/orchestrator/test_discord_bot.py`

**Interfaces:**
- Consumes: `proposal` (`what, why, evidence, expected_effect, how_we_know`, each ≤ 600 chars, forbidden patterns apply) and `hypothesis_ids` from Task 8; `EvidencePoint` (Task 6).
- Produces: `outbox/directive-v<N>.md` body sections `## What`, `## Why`, `## Evidence (Overseer)`, `## Numbers from the data (computed by code)` (per cited hypothesis: statement, test, slice, n markets, n events, runs tracked, first seen, latest effect and 90% CI, one line per run), `## Expected effect`, `## How we'll know`, `## Changes` (knob `old -> new` with range, agent section diffs, trial plan). `CONCIERGE_APPROVE_DIRECTIVES` default `1`. After `no` or expiry: cited hypotheses `status: watching`, `owner_declined_at` set, and frontmatter `knob_declined: {knob: {direction: "up"|"down", run: id}}` blocks the same knob in the same direction for `DECLINE_COOLDOWN_RUNS = 2` runs. Discord message: What, Why, Expected effect, the code numbers compact (one line per hypothesis), "Ask me about this proposal"; ≤ 1900 chars, cut only at line ends. Q&A context adds the open proposal file and its cited notebook entries when the question mentions the proposal id or "proposal".

- [ ] **Step 1: Tests** — `test_proposal_file_sections`, `test_code_numbers_match_notebook`, `test_render_under_limit_line_cut` (2 knobs, 2 sections, 3 hypotheses), `test_decline_marks_and_blocks_direction`, `test_vote_after_move_rejected_hyp_watching`, `test_approval_default_on`, `test_qa_context_includes_proposal`.
- [ ] **Step 2-4:** fail, implement, pass.

### Task 12: Docs and checks (haiku)

**Files:** `CLAUDE.md` (Phase 6, Config, Agents, Concierge), `docs/02_orchestrator_pipeline.md`, `docs/05_agent_schemas.md` (two Overseer roles, `agent_directive` field), `docs/06_concierge.md` (proposals, default approval), the blueprint status line.

- [ ] **Step 1:** sync docs to the code (no `.py` edits).
- [ ] **Step 2:** `python3 -m pytest tests -q -p no:cacheprovider` → all pass; `graphify update .`.

---

## Agent split (orchestrator)

- **Wave 1 (parallel, sonnet):** Tasks 1+2 · Task 6 · Task 9.
- **Wave 2 (parallel, sonnet):** Tasks 3+4 · Task 5 · Task 7 · Task 10.
- **Wave 3 (sonnet):** Task 8. **Wave 4 (sonnet):** Task 11. **Wave 5 (haiku):** Task 12.
- I review each diff as it lands and send gaps back to the same agent.

## Verification

- Full suite green.
- **No-change check:** on a copy of the live vault, run one stub-mode tick with the old directives file, before and after stage 3: the same ledger decisions (ignoring `ts`, `code_version`), no version bump.
- **Dry Overseer run** on the live ledger copy with the stub runner: digest under 12 KB, details under 60 KB, notebook written, floor blocks a change in the first run. Then one live-model run (2 calls, cost printed) on the copy, its proposal file and Discord render read by hand.
- After deploy: the first weekly run writes a notebook and, by the floor, proposes nothing; proposals can come from the second run on.

## Not in stage 3

Telegram/Twitter sources (separate blueprint); the audit bug fixes (separate blueprint); λ from the ledger fit (owner decision later).
