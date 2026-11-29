# Blueprint 001: Overseer improvement program

Status: **approved 2026-11-29**, **in progress (stage 2)**: stage 1 built 2026-11-29 (not yet deployed); stage 2 execution plan approved 2026-11-29, being built. Stage 3: not started.

---

## The goal

The bot should improve itself, and the Overseer is the part that does it. We build this in **3 stages**, one after the other. Each stage gets its own execution plan when we reach it.

1. **Clean data.** The Overseer must not learn from wrong or mixed-up numbers.
2. **New signals.** It must get feedback faster than "wait months for markets to end".
3. **More power, used wisely.** It controls more settings, and has a prompt and tools to study a lot of data without getting confused.

The order matters. Giving the Overseer more power before its data is clean and rich means it confidently learns the wrong lessons.

---

## Stage 1: Clean data

**Problem today:** the Overseer gets numbers that are wrong, mixed, or cut off.

What we change:

1. **Fix bad labels.**
   - A "no bet" always says the real reason: not enough edge, low confidence, event size limit, total exposure limit, or order too small.
   - Today, all of these are recorded as "not enough edge".
2. **Add missing labels.**
   - Market **category** is empty on most rows today. Filling it lets the Overseer see which topics the bot is good or bad at.
   - Every decision clearly says **which stage made it**: filter, quick check, or full research.
   - Every decision also says **which bot version** made it.
3. **Separate filtered and researched markets.**
   - When markets end, the Overseer sees them grouped by kind. For example: 12 researched, 9 rejected as "concentrated", 6 rejected as "price extreme", 3 quick skips.
   - Each group gets its own accuracy line, instead of one mixed score.
   - Filtered groups show how accurate the market price was on the markets we threw away.
4. **Clean data.**
   - Don't score a market twice.
   - Always use the bot's guess and the market price **from the same moment**.
   - Mark data from old bot versions, so old mistakes don't count against the current version.
   - Related markets (the same election, for example) count as one group, not as independent proof.
5. **The full report.** The Overseer reads all of `stats.md`. If anything ever has to be cut, the log says what.
6. **Safer automatic undo.** Undo a settings change only when the bot's advantage over the market got clearly worse, not on normal noise.

**Done when:** every number in `stats.md` means one clear thing, and you could explain any line to someone else.

---

## Stage 2: New signals (price watch)

**Problem today:** the only feedback is a market ending, which takes weeks or months.

What we add:

1. **Researched markets: did the price move toward our guess?** It checks after 1, 3, 7 and 14 days, and just before the market ends. Example: the bot says 60%, the market is at 40%, and a week later it's at 50%. That's a good sign.
2. **Filtered markets: did something big happen?** It looks for moves of 15 points or more (the Overseer can tune this in stage 3), grouped by why we filtered the market. Many big moves on markets one filter threw away means that filter may be costing us opportunities.
3. **Traded markets: entry price vs later price,** as an early profit signal.
4. **Unstable markets are marked.** A market whose price jumps up and down a lot gets a "noisy" label. Its moves are shown separately, so they don't mislead.
5. **More researched markets.**
   - The new quick filter (already built) frees research slots.
   - Price watch also gives data on filtered markets without paying for their research.
   - At deploy I'll suggest raising the research budget. You decide.
6. **Measurement only.** Price watch never trades and never changes a market's status. It only saves numbers.

**Done when:** within about a week, most researched and filtered markets have price-watch numbers, shown with their uncertainty.

---

## Stage 3: More power, used wisely

**Problem today:** the Overseer can change only 5 settings. Its prompt is simple, and it looks at one snapshot of the data.

What we change:

1. **More settings it can tune.** The biggest levers are **which markets get researched** and **when to trust a disagreement with the market**. Today the Overseer controls almost neither. You set the allowed range for each setting, and the Overseer moves only inside it.

   **A. Which markets we look at (the biggest impact)**

   | Setting | Why it matters |
   |---|---|
   | Research priority: what goes first (resolves soon, quiet market, category, size of possible bet) | Decides where research money goes. Today it's fixed to "resolves soonest". |
   | Category focus: share of research per category (elections, Fed, sports, culture, and so on) | Lets the bot do more of what it's good at and less of what it's bad at. |
   | "Concentrated" filter levels | Today it rejects 62% of the markets it rejects. |
   | Other trap filters: wide spread, sudden price move, thin volume, one dominant wallet | The same kind of filter, also fixed today. |
   | Price band and days window | Already tunable. They stay. |
   | Permanent retire: after how many fails, and which reasons retire for good | Today good markets are lost forever after temporary problems. |
   | Triage re-check period | Today a triage answer is permanent. |

   **B. When to trust a disagreement**

   | Setting | Why it matters |
   |---|---|
   | "Too big a gap" skip | Today most trades are big disagreements with very sure markets. |
   | Very-sure-market guard (new): an extra gap needed below 15% or above 85% | Targets the pattern we saw directly. |
   | Thin-evidence skip | Skips a disagreement when key questions are unanswered. |
   | Judge disagreement skip | Already tunable. It stays. |
   | Confidence rule levels (what counts as high, medium or low) | Confidence is never "high" today, so it barely tells strong research from weak. |
   | Quick-filter width | Already tunable. It stays. |

   **C. How deep we research**

   | Setting | Why it matters |
   |---|---|
   | Number of research questions and web searches per market | Cost vs quality. |
   | When research counts as old and is redone (age, price move) | Old evidence vs cost. |
   | How old an evidence line can be before it counts as stale | Today it's 180 days, too loose for markets that end in a week. |

   **D. Models and spending**

   | Setting | Why it matters |
   |---|---|
   | Share of markets per judge model (DeepSeek, Sonnet, main) | Move toward the model that measures better. |
   | Research budget per tick, under a monthly cost cap you set | More researched markets when it's worth it. |
   | Background test rates (quick-vs-full, triage) | More data where it's needed most. |

   **E. Price watch**

   | Setting | Why it matters |
   |---|---|
   | "Big move" size (starting at 15 points) | You asked for this to be tunable. |

   **Never the Overseer's (only you):**
   - **bet sizing:** trust level λ, Kelly fraction, minimum edge, exposure caps. λ will come from the code's fit on real results, with your approval.
   - **switching to live money;**
   - **the safety rules:** price-blind research, approval flags, the Overseer's own limits.
2. **The Overseer decides, and code keeps it honest.**
   - **The Overseer judges** when the evidence for a hypothesis in its notebook is enough. Then it proposes the change and monitors it afterwards. There is no fixed rule table per setting.
   - **Code calculates every number** the Overseer sees: how many markets (related markets count as one), the uncertainty range, how long the hypothesis has been tracked, and whether it held in each run. The Overseer reads these numbers and never calculates them itself, because an AI easily mistakes a few lucky markets for a pattern.
   - **Code keeps only a minimal safety floor.** A hypothesis must be tracked for at least 2 Overseer runs and have a small minimum number of independent markets before a change can be proposed.
   - **The existing hard limits stay:**
     - small steps;
     - allowed ranges per setting;
     - at most a few settings per run;
     - a cool-down period;
     - your vote;
     - automatic undo when resolved results get worse.
3. **Study the data in steps, so it isn't overwhelmed:**
   - **Step 1, overview:** code prepares a short digest of the strongest patterns, ranked, each with its sample size and uncertainty.
   - **Step 2, investigate:** the Overseer picks the patterns worth checking and gets the detailed data for those only: the individual markets, post-mortems, price paths.
   - **Step 3, decide:** propose a change, or "keep watching".
4. **A notebook: be patient but not slow.**
   - The Overseer keeps a list of **hypotheses**. Example: "markets above 85% are priced right more often than we think."
   - Each run, code updates the evidence for every hypothesis.
   - The Overseer acts only when a hypothesis is **confirmed over time and across many markets**, never on one snapshot.
   - **No fixed waiting time:** a strong, clear effect can act after fewer markets, and a weak one needs many more. It moves fast when the data is clear and waits when it isn't.
5. **Not fooled by short-term noise:**
   - It ignores noisy-labeled markets and single big news days.
   - It checks that a pattern holds in different categories and time periods before trusting it.
   - It treats related markets as one.
6. **Per-agent directives instead of changing prompts.**
   - The main agent prompts stay fixed. Only you and I change them, through a blueprint.
   - We extend the existing **directives file** the Overseer already writes, which is versioned, archived and text-checked. It's split into parts, and **each agent gets only its own part, and only if it has one**.
   - **Agents with a part:**
     - **question-writer:** which questions to ask;
     - **gap finder:** what to search again;
     - **web search and extractor:** where to look and what to pull out;
     - **judge:** how to weigh evidence;
     - **post-mortem:** what to check when a market ends.
   - **Agents without a part:**
     - **triage,** at first, because its rejections are permanent;
     - **fact-checker,** which must stay neutral;
     - **source classifier;**
     - **concierge.**
   - Example for the judge: "check any multiplier or growth rate against the record numbers you cite." Example for the question-writer: "elections: always ask for every poll from the last 2 weeks and each pollster's track record."
   - **Never allowed in a section:** anything about the market price or odds, bet sizing, the safety rules, or links. A code check rejects these, as it does today. Each section also has a size limit.
   - **Tested before trusted.** A new section first runs on about half the markets, and the other half keeps the previous version. It becomes the default only if it measures better. This is the same A/B method the bot already uses for the judge models. The notebook tracks the result.
7. **Proposals: the Overseer writes them, the concierge sends them.**
   - The Overseer writes the proposal in plain language:
     - **What:** the change.
     - **Why:** the pattern.
     - **Evidence:** how many markets, and for how long.
     - **Expected effect.**
     - **How we'll know it worked.**
   - **Code adds the real numbers** next to the Overseer's text, straight from the data, so you can see the AI isn't overstating anything.
   - **The concierge (Discord bot) sends it** with Yes / No buttons. You can ask the concierge questions about the proposal before voting. It answers from the data, read-only.
   - **Only after your Yes** does code apply the change. A No, or no answer in time, drops it. The Overseer keeps that hypothesis in its notebook and keeps watching it.

**Done when:** each Overseer proposal comes with a clear story you can check: which pattern, how many markets, how long it was observed, and why it's not noise.

---

## Not in this program

- Telegram and Twitter as evidence sources: a separate blueprint later.
- Fixing the code bugs found in the audit (old evidence reused, rules-edit rejects forever, and so on): a separate, small blueprint.

## Risks

- **A price move is not the truth.** Resolved results stay the final judge, and automatic undo uses only them.
- **More settings means more room to overfit.** That's why code calculates the numbers, hypotheses must hold over time in the notebook, there's a minimal floor, and you vote.
- **Stage 3 depends on stages 1 and 2.** We don't start it until the data is clean and the signals have run for a few weeks.

## Decided with you

- A "big move" is 15 points for now, and the Overseer can tune it.
- Price watch checks after 1, 3, 7 and 14 days, and just before the market ends.
- The directives are split per agent. Only agents that need a part get one, and triage, the fact-checker, the source classifier and the concierge stay fixed.
- The Overseer decides through its notebook. Code calculates the numbers and keeps a minimal safety floor.
- Proposals are written by the Overseer and sent by the concierge, with Yes / No buttons.
- Bet sizing stays yours only.

---

