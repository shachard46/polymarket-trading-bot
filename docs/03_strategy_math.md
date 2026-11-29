# Trade Sizing Math Protocol

Handled by the `calculate_trade_allocation` Python skill. Constants live in `config/trading_constants.py`.

Inputs: $p$ (blind researcher estimate, optional $p_{low},p_{high}$), $q$ (YES ask; NO ask defaults to $1-q$; Phase 4 passes the real CLOB asks for both sides, and shrinks $L$ to ask-depth-within-2c / `LIQ_FRAC` when the book is thinner than the order), $L$ liquidity, $D$ days to resolution, current `bankroll` $B$, `open_exposure_total`, `open_exposure_event`.
Tax (`TAX = 0.25`, the only tax mode: annual offset): Israel taxes 25% of NET annual capital gains, with losses offsetting gains within the calendar year. Trade maths is pre-tax and realised P&L is taxed as `TAX * max(0, net P&L per resolution year)` (see `orchestrator/stats/pnl.py`; `stats.md` reports pre-tax, tax and after-tax).

## Step 1: Shrink toward the market
$$p_{adj}=q+\lambda\,w(c)\,(p-q),\quad \lambda=0.3$$
$w(c)$ is the **confidence weight**, set by `SIZING_CONFIDENCE_SIGNAL` (`config/trading_constants.py`, the one-line switch):
- `code_level` (default): `CONFIDENCE_WEIGHTS` high 1.0, medium 0.5, low 0.0 from the code-scored level (`orchestrator/confidence.py`, rule v1, evidence only, never q). Low means no trade, `binding_cap = "low_confidence"` (ledger reason `low_confidence`), distinct from `min_edge`.
- `judge_score`: the judge's 1-10 score, 8-10 high, 4-7 medium, 1-3 low, same weights.
- `width` (the old rule): $w=\max\!\big(0,\,1-\frac{p_{high}-p_{low}}{0.5}\big)$, 1 when no range is given; a width $\ge 0.5$ collapses $p_{adj}$ to $q$.

When the active signal's field is missing (old research rows, replay) the skill falls back to the width rule. The range no longer implicitly blocks trades under `code_level`. All three signals (width, judge score, code level) are recorded on every researched market and compared by Brier / fitted lambda in `stats.md` 'Confidence signals'.

## Step 2: Side and edge
$e_{YES}=p_{adj}-c_{YES}$, $e_{NO}=(1-p_{adj})-c_{NO}$ (with $c_{YES}=q_{yes\_ask}$, $c_{NO}=q_{no\_ask}$). Take the larger edge; require $e\ge$ `MIN_EDGE` $=0.04$ (live), else allocation 0 and `below_edge_threshold=true`.

## Step 3: Kelly
Buying one share at price $c$ paying 1.

**Kelly (pre-tax odds):** $b=(1-c)/c$. The annual tax scales wins and losses alike at portfolio level, so it changes neither the sign of the edge nor the Kelly fraction; we deliberately do NOT inflate $f$ by $1/(1-\tau)$ (conservative). With side probability $p_s$:
$$f^*=\frac{p_s b-(1-p_s)}{b}=\frac{p_s-c}{1-c},\qquad f=0.25\,f^*$$
so the edge gate $p_s-c\ge$ `MIN_EDGE` already guarantees $f^*>0$.

## Step 4: Caps
$$\text{alloc}=\max\Big(0,\min\big(fB,\ 0.10B,\ 0.05L,\ 0.15B-\text{exp}_{event},\ 0.60B-\text{exp}_{total}\big)\Big)$$
Below `MIN_ORDER_USD` (5) the allocation is 0. `binding_cap` reports the smallest term. Shares $=\text{alloc}/c$.

`binding_cap` values and the ledger `below_edge` `reason` they map to (`p4_execution.below_reason`): `None` or `min_edge` -> `below_edge_threshold`; `low_confidence` -> `low_confidence`; `kelly` / `kelly_nonpositive` -> `kelly_nonpositive`; `min_order` -> `min_order`; `event` -> `event_cap`; `total` -> `total_cap`; `liquidity` -> `liquidity_cap`; `f_max` -> `f_max_cap`. Any other value raises.

## Step 5: Time
$D$ does not affect size. The skill returns informational `edge_per_day = edge / max(D,1)`. The gate (caller) uses `MIN_DAYS_TO_RESOLUTION = 7` and `MAX_DAYS_TO_RESOLUTION = 60`.

## Worked example 1 (YES)
$p=0.80$, $q=0.50$, no range, $B=1000$, $L=50{,}000$, no exposure.
- $p_{adj}=0.5+0.3(0.3)=0.59$; $e_{YES}=0.09$, $e_{NO}=0.41-0.50=-0.09$ -> YES at 0.50.
- $b=0.5/0.5=1$; $f^*=(0.59-0.41)/1=0.18$; $f=0.045$.
- Caps: Kelly 45, $F_{max}$ 100, liquidity 2500, event 150, total 600 -> **alloc = 45 USD**, shares 90, binding cap `kelly`.

## Worked example 2 (NO)
$p=0.20$, $q_{yes}=0.50$, $q_{no}=0.48$, same bankroll/liquidity.
- $p_{adj}=0.5-0.09=0.41$; $e_{YES}=-0.09$, $e_{NO}=0.59-0.48=0.11$ -> NO at 0.48.
- $b=0.52/0.48=1.08333$; $f^*=(0.59-0.48)/0.52=0.211538$; $f=0.052885$.
- **alloc = 52.8846 USD**, shares 110.1763, binding cap `kelly`.

## Worked example 3 (small edge)
$p=0.70$, $q=0.50$: $p_{adj}=0.56$, edge 0.06 $\ge$ 0.04. $f^*=0.12$, $f=0.03$ -> alloc 30 USD.

## Effective minimum $|p-q|$ to trade
Edge gate: $\lambda\,|p-q|\ge$ `MIN_EDGE` (no range) -> $|p-q|\ge 0.04/0.3\approx0.133$ at any $q$ (also bounded by the 0.40 misread gap above). A range narrows the shrink and raises the bar.

## Paper-only sizing overrides

While `PAPER_TRADE_MODE` is true the skill defaults to the looser `PAPER_LAMBDA = 0.5` and `PAPER_MIN_EDGE = 0.03` (via `effective_lambda()` / `effective_min_edge()`, read at call time) so outcomes accumulate faster for `fit_lambda`. Live (`PAPER_TRADE_MODE = False`) uses `LAMBDA = 0.3` / `MIN_EDGE = 0.04`, unchanged. Example: $p=0.42$, YES ask $0.29$ gives $e=0.065$ in paper (trades) but $0.039$ live (`below_edge`). `traded` / `below_edge` ledger rows record the `lam` and `min_edge` used.
