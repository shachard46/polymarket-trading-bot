# 001 Stage 2 execution plan: price watch

Blueprint: [001-overseer-improvement.md](001-overseer-improvement.md), stage 2. Status: **approved 2026-11-29**, built 2026-11-29 (not yet deployed).

Base: stage 1 (clean data) committed first. Price watch reuses its labels: `scoring_group`, era, `category_group`, `q_research`.

## What it does, in one paragraph

After every tick, code looks at each market the bot made a decision on (researched, quick-skipped, filtered, traded). At fixed moments after that decision (1, 3, 7 and 14 days, and 1 day before the market ends) it reads the market price from Polymarket's free price history and saves one row. For researched markets the row says whether the price moved toward the bot's guess. For filtered markets it says whether the price made a big move (15 points or more). For trades it compares the entry price with the later price. Markets whose price jumps around a lot get a "noisy" label. Nothing is traded, filtered or changed: it only saves numbers, and the stats report and the Overseer read them.

## Facts checked against the live API (2026-11-29)

- CLOB `GET /prices-history?market=<token>&startTs=<unix>&fidelity=60` returns roughly hourly points from `startTs` up to now (gaps where nothing traded). `endTs` is ignored. A window starting 40 days back works.
- `interval=max&fidelity=1440` gives the whole life of a market at daily resolution. Hourly with `interval=max` stops at 31 days.
- The existing `fetch_price_history` (integrity check) asks for `interval=1m&fidelity=1440`, which is the last month only. Price watch needs its own fetch with `startTs`.
- The API is public and free; the cost is time and rate limits, not money.

## Row contract (between the two work packages)

New file `Vault/05_Ledger/price_watch.jsonl` (append-only, like `web_filter.jsonl`; not in `decisions.jsonl`, so decision stats and the resolution sweep are unaffected). One row per (market, group, anchor, checkpoint), written once:

| Field | Meaning |
|---|---|
| `market_id`, `event_id`, `category_group` | from the anchor row |
| `group` | `scoring_group` of the anchor row (`full_research`, `quick_skip`, `triage_reject`, `gate_reject:<reason>`, `shadow`) |
| `era`, `directive_version`, `code_version` | of the anchor row |
| `anchor_ts`, `q0` | decision time and price then (`q_research` when present, else `q`) |
| `p` | the bot's estimate when the group has one, else null |
| `checkpoint` | `1d`, `3d`, `7d`, `14d`, `pre_end` |
| `checkpoint_ts`, `q_t`, `point_age_hours` | the moment and the price at it (last point at or before it, at most 72 h older: no trade means the price is unchanged; otherwise no row yet) |
| `missing` | true on a terminal row: checkpoint more than 48 h past with no usable point, or 3 failed fetches in a row for the market; it is never fetched again |
| `move` | `q_t - q0` |
| `toward` | `move` signed toward the guess: `move * sign(p - q0)`; null when no p or `abs(p - q0) < 0.02` |
| `gap_closed` | `move / (p - q0)`, clipped to [-2, 2]; null like `toward` |
| `max_abs_move` | largest `abs(q - q0)` between anchor and checkpoint |
| `big_move` | `max_abs_move >= PRICE_WATCH["big_move"]` (0.15) |
| `entry`, `clv` | traded only: entry price of the bought side and the later price of that side minus entry |
| `daily_std`, `noisy` | std of daily price changes in the 7 days before the anchor; `noisy = daily_std > PRICE_WATCH["noisy_daily_std"]` (0.05) |
| `ts` | when the row was written |

Anchor rule: per (market, group) the latest decision row by `ts` (same rule as stage 1 scoring). If a market is researched again later, the new research starts a new set of checkpoints; old rows stay.

## Package A (sonnet): collect the numbers

1. `polymarket_api.fetch_price_path(token_id, start_ts) -> [(t, p)] | None`: `startTs` + `fidelity=60`, YES token (by label, as everywhere), `None` on any error, never raises.
2. New module `orchestrator/price_watch.py`:
   - pure `anchors(rows)`: the anchor of each (market, group), from decision rows;
   - pure `due_checkpoints(anchor, done, now, end_date)`: which checkpoints are in the past and not yet written;
   - pure `checkpoint_row(anchor, path, checkpoint)`: the row above, or None when the path has no point close enough;
   - `run(vault, now)`: reads the ledger and the written keys, fetches one path per market that has a due checkpoint (start = anchor minus 7 days, so the same call gives the noisy label), writes rows. Markets fetched concurrently (`PRICE_WATCH["workers"]` 8), at most `PRICE_WATCH["max_fetch_per_tick"]` 300 markets per tick, oldest due first. A watch ends after `pre_end` is written.
   - `pre_end` is 24 h before `end_date`. It is computed when that moment is past, also for markets that already closed.
3. Called from the loop after Phase 5 (`orchestrator/loop.py`), inside a try/except that logs and never breaks the tick. One INFO line per tick: markets due, fetched, rows written, fetch failures.
4. Constants: `PRICE_WATCH` in `config/trading_constants.py` (`checkpoints_days` 1/3/7/14, `pre_end_hours` 24, `max_point_age_hours` 72, `missing_after_hours` 48, `max_fetch_failures` 3, `big_move` 0.15, `noisy_daily_std` 0.05, `min_direction_gap` 0.02, `workers`, `max_fetch_per_tick`). Fixed for now; stage 3 makes `big_move` an Overseer setting.
5. Backfill is automatic: on the first run every past checkpoint of every old decision is due, so the ~800 watched markets fill in over about 3 ticks because of the per-tick cap.

Tests: anchor rule (latest by ts, per group, re-research starts a new anchor); due checkpoints and `pre_end`; point lookup with the 6 h limit; `toward` / `gap_closed` signs and the 0.02 dead zone; `big_move` uses the max over the window, not only the end; `clv` for YES and NO trades; noisy label; idempotence (a second run writes nothing); the fetch cap; failure of one fetch does not stop the others; the tick survives an exception. No network: fake the fetch.

## Package B (sonnet): report it, and teach the Overseer to read it

1. `orchestrator/stats/price_watch.py` (pure, over `price_watch.jsonl` rows), rendered as a new `stats.md` section **"Price watch (early signal, not the final result)"**, noisy markets left out and counted on a separate line:
   - **Researched** (`full_research`, `quick_skip`, `shadow`), per checkpoint: n markets, n clusters, share that moved toward the guess, mean `toward` with a cluster CI (by `event_id`), mean `gap_closed`. Current era and all eras, like the stage 1 table.
   - **Filtered** (`triage_reject`, each `gate_reject:<reason>`), per group: share with a big move by 14 days and by `pre_end`, with a cluster CI, next to the same share for `full_research` markets as the baseline. A filter whose markets move a lot more than the baseline may be throwing away opportunities.
   - **Traded:** mean `clv` per checkpoint.
   - **Is the early signal worth anything?** For researched markets that have resolved: how often the 7-day direction agreed with the result, and the Brier of the 7-day price compared with the price at research time. This tells the Overseer how much to trust the price watch at all.
2. Render the section before the long per-market tables (stage 1 keeps those last, so the cap never drops this section first).
3. Overseer `AGENTS.md` "Reading the data" gets a paragraph: price watch is an early hint, never proof on its own; a lesson needs a large n and a CI that excludes 0, and should agree with resolved results when there are any; noisy markets are already left out; automatic undo uses resolved results only. No new payload key: it reaches the Overseer through `stats_md`.

Tests: each table on hand-built rows; noisy exclusion; cluster CI (siblings widen it); filtered vs baseline; the "worth anything" table; render snapshot; the section survives the stats cap order.

## Package C (haiku): docs and checks

Update `CLAUDE.md` (a Price watch line after Phase 5, the new ledger file, Testing notes for the fake fetch), `docs/02_orchestrator_pipeline.md`, `docs/05_agent_schemas.md` (Overseer reading rules). Run the full suite and `graphify update .`.

## Order and rules

- A and B run in parallel; they share only the row contract above. B's tests build rows directly.
- I review each diff and send gaps back to the same agent.
- C last. No commit, push or deploy without the owner.

## Verification

- Full suite green.
- Dry run on a copy of the live ledger with **real** price-history calls (public, read-only), into a scratch vault: check that most watched markets get rows, that checkpoints line up with the anchor times, and spot-check 5 markets by hand against the Polymarket chart. Render `stats.md` and read the new section.
- Measure the run time of one tick with the backfill, so the cap is right before deploy.
- After deploy: within a few ticks most watched markets have rows; the INFO line shows few fetch failures.

## Choices I made (tell me if you want them different)

- **Checkpoints are counted from the decision time,** not from when the market was first seen.
- **`pre_end` = 1 day before the end.** On the last day prices move on the result itself, which says nothing about our research.
- **Noisy = daily moves averaging more than 5 points (std) in the week before the decision.** It's saved as a number too, so the line can be moved later without losing data.
- **A move smaller than 2 points between our guess and the price has no direction,** so it doesn't count as "toward" or "away".
- **Separate ledger file,** so none of the stage 1 numbers change.

## Not in stage 2

Making `big_move` and other settings tunable by the Overseer, the notebook, and proposals (stage 3). Telegram/Twitter sources (separate blueprint).
