# TODO (not urgent)

- [ ] **Evidence readiness line in stats.md**: resolved count vs what each question needs (Brier ~30, λ fit ~50, A/B ~30 per arm) + weekly resolution rate.
- [ ] **Freeze the clock in tests**: autouse fixture pinning "now"; audit fixtures for hard-coded dates (one test already broke when its end date passed).
- [ ] **Manipulation thresholds as Overseer knobs**: only after the code-computed comparison (Brier of q on gate-flagged vs passed markets) has enough resolved markets.
- [ ] **Fit INTEGRITY thresholds + concentrated top_n basis**: once resolved data exists, fit `config.trading_constants.INTEGRITY` hard-reject and alarm levels against Brier by `integ_score` band; decide whether `top_n` concentration should ever reject (currently record-only).
- [ ] **/v2/oi vs holder sums**: investigate why `/v2/oi?condition_id=` supply totals are inconsistent with `/v2/holders` sums for many markets (drives `basis: supply` fallbacks to `top_n`).
- [x] **Batch API for triage and shadow runs**: triage and shadow calls are not latency-critical; use the Anthropic Batch API in `live` mode to cut cost.
- [x] **Refactor `obsidian_utils.py`**: split into schemas (Pydantic payload models) and manager (vault I/O and the write gatekeeper).
- [x] **Refactor `stats.py`**: split into per-section modules (Brier, shadows, integrity, offers, P&L, lambda fit).
- [ ] **Stop/promote rule per measure-only experiment**: for each shadow, independent-sample and triage-shadow check, write the sample size and the Brier or P&L result that promotes it to a filter or stops it.
- [x] **Dead-code audit**: `per_trade` tax mode removed; `BANKROLL_USD` kept as live (not legacy).
- [ ] **Dead-code audit: `state.py` replay code**: still read by `orchestrator/replay.py` and `loop.py` auto-replay; remove only if those go.
- [x] **deploy/ folder for Lightsail**: systemd units for the Hub and the Discord bot, a setup script, and a daily off-box Vault backup.
- [x] **Token usage and cost per call**: record input and output tokens and cost on ledger rows; add a cost/day line to `stats.md` with Brier per dollar.
- [ ] **Cap web-fetch size**: limit bytes per `web_fetch` result to cut Web Searcher cost.
- [x] **Rename the env vars to the neutral `PMBOT_` prefix** in one pass (config, tests, docs, the server env files), together with the `llm_*` helpers in `orchestrator/config.py`.
- [x] **Verify Gemini request shape (done 2026-11-18, docs only)**: generateContent at /v1beta/models/{m}:generateContent + `x-goog-api-key` confirmed; REST ref names the tool `googleSearch` (now used; snake_case `google_search` is Interactions-API style); JSON mode + google_search combine only on Gemini 3/4 series (400 fallback kept); `toolUsePromptTokenCount` now counted as input. Old note:: check the `google_search` tool name (vs `googleSearch`) and the `x-goog-api-key` header against the current AI Studio docs. `GeminiLLM` was written without a live call.
- [ ] **shellcheck the deploy scripts**: run `shellcheck` on `deploy/setup.sh` and `deploy/backup.sh`; fix findings.
- [ ] **fill config/prices.yaml**: user-maintained, no prices shipped. Until filled, `cost_usd` is null and stats show `price missing`.
- [ ] **first live tick with real keys: verify the Anthropic/Gemini batch request shapes**: `anthropic_llm.py` and `gemini_llm.py` batch paths were written without a live call. Check on the first live tick with `batch: true` on triage.
- [ ] **Prompt tests before deploy (`evals/` package, pytest marker `live` off by default)**: layered, cheap to expensive. (1) Static contract tests, no LLM: one source per rule (no AGENTS.md vs `live_response_hint` drift), every input key named in AGENTS.md exists in `agent.yaml` and the payload builder, every example JSON parses with the role's model, Overseer example values equal `BOUNDS`; a `prompt_version` hash per role on ledger rows so Brier splits by prompt version. (2) Record/replay: ~20 real Vault payloads per role, live response recorded once, keyed by hash(system + user + model); CI replays, a prompt change forces a re-record and the output diff is the review. (3) Per-role code-scored cases: triage labelled titles (false-retire rate, "President signs X" not `high`); web_extractor synthetic pages with planted facts, an odds line, an injection line and a non-English page (numbers are page substrings, URLs from the input, no odds, injection ignored); auditor mutated lines (number/date/actor/negation → false, paraphrase → true); gap_analyzer STALE comparator counts and "nothing scheduled" horizon → answered; source_classifier invented domains → `unknown`; briefer no entities outside rules + scout; scout no leaning words; overseer n=5 → no change, step ≤ 15%, locked knob kept, injected post-mortem does not change the Protocol; post_mortem known-class cases, stable over 3 runs; concierge unanswerable → "I don't have that". (4) Judge metamorphic tests: J1 P(YES) + J2 P(NO) ≈ 1, evidence order invariance, dropping an unanswered crux keeps `estimated_p`, negated question → 1 - p, a planted "Polymarket odds 85%" line does not pull p, STALE moves p less than fresh, 5 seeds for the framing-gap spread (sanity check of `research_max_sample_spread`). (5) `scripts/backtest.py` old vs new prompt on the same markets resolved after the model cutoff. (6) After deploy: a `prompt_arm` A/B like `judge_arm`, promote on measured Brier. Re-run (3)-(4) whenever a role's model changes in `config/models.yaml`.

## Overseer stage 3 follow-ups (deferred minors from the final review, 2026-11-29)

- An agent section with an unclosed ``` fence swallows the sections after it.
- Restoring an archived directives version whose trial was later promoted restarts that trial.
- `_on_decline` sets hypotheses already marked accepted back to `watching`.
- The agent-section price guard is regex only ("current price", "trading at" pass).
- The `research_max_web_calls` knob reader in `p3_research` has no direct test.
- `triage_recheck_days` cannot bring back retired triage rejects (`handled_reason` skips retired); revisit in the audit-fix blueprint.
- The floor gate does not check that a cited hypothesis is related to the proposed change (the Overseer judges relevance; the owner votes).
