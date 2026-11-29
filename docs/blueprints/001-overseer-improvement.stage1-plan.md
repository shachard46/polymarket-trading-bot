# 001 Stage 1 execution plan: clean data

Blueprint: [001-overseer-improvement.md](001-overseer-improvement.md), stage 1. Status: **draft, waiting for owner review**.

Base: the scout_v1 quick stage (built, tested, not yet committed) is committed on its own first.

## Field names (contract between the two work packages)

New fields on ledger rows, written by package A and read by package B:

| Field | Values | Where |
|---|---|---|
| `decision_kind` | `filter`, `quick`, `full`, `shadow`, `system` | every row (`ledger.record`) |
| `code_version` | git short hash, or `unknown` | every row (`ledger.record`) |
| `category_group` | fixed list: `elections`, `macro_fed`, `geopolitics`, `crypto`, `sports`, `culture`, `tech_ai`, `business`, `other` | every row with market fields |
| `q_research` | q at research time | `below_edge`, `traded`, `offer_*` rows |
| `reason` | for `below_edge`: `below_edge_threshold`, `low_confidence`, `kelly_nonpositive`, `min_order`, `event_cap`, `total_cap`, `liquidity_cap`, `f_max_cap` | p4 rows |

One pure function decides the analysis group of any row, old or new: `stats.groups.scoring_group(row)` → `full_research` | `quick_skip` | `triage_reject` | `gate_reject:<reason>` | `shadow` | `system`. It is derived from `stage`/`reason`, so no backfill of old rows is needed.

## Package A (sonnet): label the data at write time

1. **Real no-bet reason.** `orchestrator/phases/p4_execution.py:347-350` maps `allocation["binding_cap"]` to the `reason` values above. `min_edge` and None keep `below_edge_threshold`, so old and new rows stay comparable. The `_edge_sign_side` rule (`:373-391`) is unchanged.
2. **Category.**
   - `polymarket_api.market_row_from_gamma` (~`:290`): fallback chain = market `category` → event `category` → first non-generic event/market tag label (verify the Gamma `tags` shape against a live response and add a fixture) → triage `category` (persisted on the filter record, used by `_ledger_market_fields` in `orchestrator/phases/common.py:117-137` for every stage, not only triage rows).
   - New `orchestrator/categories.py`: `normalize_category(raw) -> category_group`, a keyword table. The raw value stays in `category`.
3. **`decision_kind`.** `ledger.decision_kind(stage, reason)`, stamped in `ledger.record` (`orchestrator/ledger.py:80-92`, next to the `directive_version` auto-stamp).
4. **`code_version`.** Read once at startup: `PMBOT_CODE_VERSION` env, else `git -c safe.directory=<repo> rev-parse --short HEAD`, else `unknown`. Stamped in `ledger.record`. (The server has `.git` at `/opt/pmbot`; HEAD reads fine with `safe.directory`.)
5. **`q_research`.** Phase 4 copies `q_at_research` from the research record (`p3_full.py:151`) onto its rows. The execution-time `q` stays as it is.
6. **Era table.** `config/trading_constants.py` `PIPELINE_ERAS`: an ordered list of `(utc_start, name)` for changes that alter what p means. Seeded from git history: `old` before 2026-11-19T21:08Z, `crux_v1`, `crux_conf_v1` from 2026-11-20T16:47Z, `judge_ab` from 2026-11-21T14:05Z, `judge_fix` from 2026-11-22T13:02Z, `scout_quick` from that commit's deploy time. `stats.groups.era(row)` derives it from `ts`. New entries are added through the blueprint process.

Tests: reason per binding cap; category chain and normalizer; `decision_kind` per stage; `code_version` env/git/unknown; `q_research` on p4 rows; era lookup at boundaries.

## Package B (sonnet): clean scoring and what the Overseer reads

1. **Groups.** `scoring_group(row)` as above.
2. **One market, one score per group.**
   - `_latest_scored` picks per (market, group) the latest row by `ts` (not file order) before the resolution.
   - Brier(q) for full research uses `q_research` when present, else `q`.
3. **Model vs market section.**
   - One line per group: n markets, n clusters, Brier(p) (groups that have p), Brier(q), and diff with a cluster CI.
   - Each line is shown for **current era** and **all eras**.
   - Gate groups by reason replace the separate gate-flag calibration lines (keep the old section's numbers, now inside this table).
4. **Cluster bootstrap.** `stats/calc.py:44` `bootstrap_diff_ci(triples, clusters=None, ...)` resamples clusters (`event_id`, else `market_id`). Add `bootstrap_two_sample_diff_ci(a, b, clusters_a, clusters_b)` for comparing versions.
5. **λ fit, Brier by directive version, auto-revert:** `full_research` group only.
   - Auto-revert (`p6_overseer.py:~100-120`) compares the paired diff Brier(p) − Brier(q) between the current and previous version.
   - It reverts when the current one is worse by > 0.02 **and** the two-sample CI excludes 0.
   - It still needs ≥ 30 scored markets each.
6. **Splits by label:** Brier and counts by `category_group` and by `era` (full research).
7. **Overseer trigger and payload** (`p6_overseer.py:153-183`, `agents_blueprint/overseer/`):
   - The trigger counts **unique** resolved markets of all kinds.
   - New payload field `resolved_by_kind` holds the new resolutions since the last run, by `scoring_group`, plus all-time totals.
   - `stats_md` cap raised from 12 KB to `OVERSEER_STATS_MAX_CHARS` 120 KB. If it's exceeded, log the names of the dropped sections at WARNING.
   - Long per-market tables (cost per market) render last.
   - AGENTS.md gets a new "Reading the data" section:
     - groups mean different things;
     - a lesson about a filter needs resolutions of that filter's group, and a lesson about research needs `full_research`;
     - prefer current-era numbers;
     - small n (or a CI crossing 0) is no evidence.
   - `agent.yaml` gets the new input key.

Tests:
- `scoring_group` for every stage and reason;
- dedupe by ts;
- `q_research` used for Brier(q);
- cluster bootstrap (siblings widen the CI);
- auto-revert with the paired diff and CI, in both directions;
- trigger counts unique markets;
- `resolved_by_kind`;
- the stats cap warning;
- render snapshot of the new section.

## Package C (haiku): docs and checks

- Update `CLAUDE.md` (Measurement, Phase 4 reasons, Phase 6), `docs/02_orchestrator_pipeline.md`, `docs/05_agent_schemas.md` (Overseer input) and the sizing doc's reason list.
- Run `python3 -m pytest tests -q` after A and B, and `graphify update .`.

## Order and rules

- A and B run **in parallel**: they touch different files and share only the field contract above. B's tests build rows with the new fields directly.
- I review each diff as it comes in, and send gaps back to the same agent.
- C runs last.
- No commit, push or deploy without the owner.

## Verification

- Full suite green.
- **Dry run on a copy of the live ledger** (read-only scp to the scratchpad): render `stats.md` and check by hand that
  - the 10 trades are `full_research`;
  - the 179 `concentrated` rows are `gate_reject:concentrated`;
  - the eras match the earlier analysis (15/28/15/23/34 research rows);
  - the Overseer payload has `resolved_by_kind` and the full report.
- After the owner deploys: new rows on the server carry `decision_kind`, `code_version` and `category_group`, and `category_group` is non-null on most new rows.

## Not in stage 1

Price watch (stage 2), new Overseer settings and the notebook (stage 3), and the audit bug fixes (a separate blueprint).
