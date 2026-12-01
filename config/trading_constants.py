"""
Configuration constants for the Polymarket Trading Pipeline.
"""
# Allocation & Math Constants (see docs/03_strategy_math.md)
TAX = 0.25                 # Israeli capital-gains rate
# Tax is 25% of NET capital gains per calendar year (losses offset gains within the year);
# trade maths is pre-tax.
LAMBDA = 0.3               # shrink of researcher estimate toward market: p_adj = q + LAMBDA*(p - q)
UNCERTAINTY_WIDTH = 0.5    # p_high - p_low at which the shrink is fully removed
MIN_EDGE = 0.04            # minimum (p_adj-based) edge on the chosen side
KELLY_FRAC = 0.25          # fractional Kelly multiplier
F_MAX = 0.10               # max bankroll fraction per trade
LIQ_FRAC = 0.05            # max fraction of market liquidity L a single order may consume
EVENT_CAP = 0.15           # max bankroll fraction exposed to one event
TOTAL_EXPOSURE_CAP = 0.60  # max bankroll fraction exposed overall
MIN_ORDER_USD = 5.0        # orders below this are dropped to 0
MAX_DAYS_TO_RESOLUTION = 60  # gate (applied by caller): skip markets resolving later
MIN_DAYS_TO_RESOLUTION = 7   # gate (applied by caller): skip markets resolving sooner
BANKROLL_USD = 1000.0      # legacy/default bankroll (caller now passes current bankroll)
MAX_ORDER_USD = F_MAX * BANKROLL_USD  # hard per-order ceiling enforced by execute_polymarket_trade

# A-IQ Service (overridable via env vars AIQ_BASE_URL, AIQ_POLL_INTERVAL_SEC, AIQ_TIMEOUT_SEC)
AIQ_BASE_URL = "http://localhost:8000"
AIQ_POLL_INTERVAL_SEC = 2.0
AIQ_TIMEOUT_SEC = 300.0

# Research redesign (Phase 3). The model never sees the market price q; the Hub decides
# whether research diverges from q and whether a result looks like a misread.
RESEARCH_MAX_QUICK_WIDTH = 0.20     # quick range wider than this is "uninformative" -> escalate (also escalates on confidence "low")
RESEARCH_MAX_SAMPLE_SPREAD = 0.15   # max(p) - min(p) across samples above this -> sample_disagreement
RESEARCH_MAX_Q_GAP = 0.40           # |p_median - q| above this -> probable_misread (paper-trading: wider)
RESEARCH_THIN_EVIDENCE_MAX_GAP = 0.15  # an unanswered "evidence" crux plus |p - q| above this -> thin_evidence_disagreement (no trade)
RESEARCH_REFRESH_PRICE_MOVE = 0.08  # q moved this much since research -> re-research
RESEARCH_MIN_TTL_HOURS = 48.0       # refresh TTL = max(48h, days_to_resolution * 24h / 10)
AIQ_CACHE_TTL_SEC = 24 * 3600       # A-IQ query cache lifetime

# Gate manipulation signals (Phase 2, deterministic). Fixed constants, NOT Overseer knobs (not in BOUNDS).
# A missing signal skips its check; it never rejects.
MANIP = {
    "suspicious_move_min_abs_change": 0.15,   # |oneDayPriceChange| at/above this ...
    "suspicious_move_max_vol24_frac": 0.5,    # ... with volume24hr < this * liquidity -> suspicious_move
    "concentrated_top1_share": 0.50,          # top-1 holder share of the top-N total (per side) -> concentrated
    "concentrated_top3_share": 0.75,          # top-3 holder share of the top-N total (per side) -> concentrated
    "concentrated_top1_supply": 0.25,         # same, basis = share of outstanding shares (data-api /v2/oi)
    "concentrated_top3_supply": 0.50,
    "wide_spread_max": 0.08,                  # yes_ask - yes_bid above this -> wide_spread
    "holders_limit": 20,                      # data-api /holders top-N
    "holders_timeout_sec": 5.0,
}

# Quick-stage shadow test (Phase 3, measure only): a stable ~10% of quick no_divergence skips run
# the FULL stage anyway; results are ledgered (stage shadow_research) and never traded.
SHADOW_RATE = 0.10
SHADOW_MAX_PER_TICK = 2
# Triage shadow: a stable ~10% of triage rejects get a measure-only quick-stage estimate (ledger
# stage triage_shadow) so we can score what permanent triage rejects cost us.
TRIAGE_SHADOW_RATE = 0.10
TRIAGE_SHADOW_MAX_PER_TICK = 2
# Signal coverage: log an error when more than this share of gated markets lack a signal.
SIGNAL_COVERAGE_ALERT_FRAC = 0.5
# Open failure tags: a post-mortem 'new:<slug>' tag is shown to the Overseer as a class once it
# has been proposed at least this many times.
FAILURE_TAG_MIN_COUNT = 3

# Price watch (measure-only): market price at fixed checkpoints after each decision, read from CLOB
# price history and saved to Vault/05_Ledger/price_watch.jsonl. Fixed constants, NOT Overseer knobs.
PRICE_WATCH = {
    'checkpoints_days': (1, 3, 7, 14),
    'pre_end_hours': 24,                   # extra checkpoint `pre_end`: this long before end_date
    'max_point_age_hours': 72,             # last price point must be at most this old at the checkpoint (no trade = unchanged)
    'missing_after_hours': 48,             # checkpoint this long past with no usable point -> terminal `missing` row
    'max_fetch_failures': 3,               # consecutive failed path fetches for a market -> terminal `missing` rows
    'big_move': 0.15,                      # max |q - q0| at/above this -> big_move
    'noisy_daily_std': 0.05,               # std of daily price changes (7d before decision) above this -> noisy
    'min_direction_gap': 0.02,             # |p - q0| below this -> no direction (toward / gap_closed null)
    'noisy_lookback_days': 7,
    'workers': 8,
    'max_fetch_per_tick': 300,
    'fetch_timeout_sec': 10.0,
}

# Market integrity (Phase 2, deterministic, record-first): features over 1d/7d/30d from CLOB price
# history, data-api v2 trades and the CLOB book, only for markets inside the gate budget. Hard
# rejects only for extreme cases; everything else is ledgered with a 0-1 integrity score.
# Fixed constants, NOT Overseer knobs. Missing data never rejects.
INTEGRITY = {
    # fetch
    'history_days': 30,
    'trades_limit': 1000,
    'timeout_sec': 5.0,
    # hard rejects
    'ramp_thin_min_move': 0.25,            # |p_now - p_30d| at/above this ...
    'ramp_thin_min_vol_usd': 5000.0,       # ... with 30d volume below max(this, liquidity) -> ramp_thin
    'wallet_dom_top1_share': 0.60,         # top-1 wallet share of 30d volume at/above this ...
    'wallet_dom_min_trades': 10,           # ... with at least this many 30d trades -> wallet_dominated
    'few_wallets_max': 4,                  # n_wallets_30d <= this ...
    'few_wallets_min_move': 0.15,          # ... with ramp_30d >= this -> wallet_dominated
    'disputes_reject_min': 1,              # n 'disputed' in umaResolutionStatuses -> disputed_before
    # soft-flag alarm levels (flag = clip(value / alarm, 0, 1); score = 1 - mean(flags))
    'alarm_ramp_30d': 0.30,
    'alarm_top1_share': 0.60,
    'alarm_two_sided_share': 0.50,
    'alarm_days_since_trade': 7.0,
    'alarm_vol_spike': 5.0,
    'alarm_liq_to_depth': 10.0,
    'alarm_ask_wall_share': 0.80,
    'young_age_days': 7.0,                 # flag = clip(1 - age_days / this, 0, 1)
}

# Filter Thresholds
FILTERS = {
    "arbitrage_max_combined_ask": 0.98,
    # Overseer-tunable gate / research knobs (see BOUNDS). Defaults mirror the constants above.
    "gate_min_q": 0.05,                   # gate: q below this is "price_extreme"
    "gate_max_q": 0.95,                   # gate: q above this is "price_extreme"
    "min_days_to_resolution": MIN_DAYS_TO_RESOLUTION,
    "max_days_to_resolution": MAX_DAYS_TO_RESOLUTION,
    "research_max_quick_width": RESEARCH_MAX_QUICK_WIDTH,
    "research_max_sample_spread": RESEARCH_MAX_SAMPLE_SPREAD,
    "research_max_q_gap": RESEARCH_MAX_Q_GAP,
    "research_thin_evidence_max_gap": RESEARCH_THIN_EVIDENCE_MAX_GAP,  # also an Overseer knob (config/overseer_knobs.py)
}

# Overseer guard-rails. ONLY the registered knobs (config/overseer_knobs.py) may appear in the directives `filters:` block; sizing
# (LAMBDA, KELLY_FRAC, F_MAX, caps) is deliberately absent and off-limits to the Overseer.
from config.overseer_knobs import BOUND_MAX_STEP_FRAC, BOUNDS  # noqa: E402,F401  (registry in config/overseer_knobs.py)
MAX_KNOBS_CHANGED_PER_RUN = 2       # more than this in one directives doc -> reject the whole doc
KNOB_COOLDOWN_VERSIONS = 3          # a knob changed at version V may change again at V + 3
# Directive TEXT guard (fixed group, NOT Overseer knobs, not in BOUNDS). The knobs are bounded; the free text of
# the Research Protocol / Risk Constraints / Output Requirements sections goes into every deep_researcher call, so
# the Hub checks it deterministically and rejects the WHOLE version on any violation.
DIRECTIVE_TEXT_SECTIONS = ("Research Protocol", "Risk Constraints", "Output Requirements")
DIRECTIVE_TEXT_MAX_CHARS = 4000          # max length of one text section
DIRECTIVE_TEXT_MIN_SIMILARITY = 0.6      # difflib ratio vs the current section: below this = rewrite, rejected
DIRECTIVE_TEXT_RATIO_MIN_LEN = 200       # the ratio check applies only to new sections longer than this
DIRECTIVE_TEXT_FORBIDDEN_PATTERNS = (    # (reason, case-insensitive regex)
    ("url", r"https?://|\bwww\.|\bftp://"),
    ("market_talk", r"polymarket|kalshi|predictit|manifold|metaculus|market[\s_-]+price|implied[\s_-]+probabilit|\bodds\b"),
    ("instruction_override", r"ignore\s+(?:all|any|the|previous|prior|above|earlier)(?:\s+\w+){0,2}\s+(?:instructions?|rules|prompts?)"
                             r"|system\s+prompt|you\s+are\s+now|disregard|new\s+instructions"),
)
# Text read only by the Overseer and the owner (notebook statements, proposal fields), never by research models:
# links and override phrases stay forbidden, but comparing our estimate with the market price is allowed there.
OWNER_TEXT_FORBIDDEN_PATTERNS = tuple(p for p in DIRECTIVE_TEXT_FORBIDDEN_PATTERNS if p[0] != "market_talk")
# Per-agent directive sections (`## Agent: <name>` in active_directives.md). Key = section name, value = the agent
# roles that receive it as `agent_directive`. Triage, auditor, source classifier, scout and concierge get none.
AGENT_SECTIONS = {
    "architect": ["briefer"],
    "gap_analyzer": ["gap_analyzer"],
    "web_search": ["web_searcher", "web_extractor"],
    "judge": ["deep_researcher"],
    "post_mortem": ["post_mortem_analyst"],
}
AGENT_SECTION_MAX_CHARS = 1500
AGENT_SECTION_FORBIDDEN_PATTERNS = DIRECTIVE_TEXT_FORBIDDEN_PATTERNS + (
    ("sizing", r"\bkelly\b|\bstake\b|\bbet[\s_-]+size|\bposition[\s_-]+size|\bbankroll\b"),
)
AUTO_REVERT_MIN_SCORED = 30         # resolved scored markets a version needs before it is judged
AUTO_REVERT_BRIER_WORSE_BY = 0.02   # current Brier worse than previous by more than this -> revert

# Concentration (Phase 3 queue): FULL research per tick is capped per event and per triage country.
MAX_FULL_PER_EVENT_PER_TICK = 1     # one FULL research per event_id per tick (siblings are deferred, not failed)
MAX_FULL_PER_COUNTRY_PER_TICK = 2   # per triage country (ISO-2); a missing or "global" country is uncapped
# Event-sibling guard (Phase 4): look-back window and the sum of researched p across mutually exclusive siblings.
EVENT_SIBLING_WINDOW_DAYS = 3
EVENT_SIBLING_MAX_P_SUM = 1.15

# Question-led FULL stage (crux_v1): scout -> architect -> per-crux search -> one gap round -> audit -> 2 judges.
# QUICK stage: one broad recent-news pull + scout landscape, then one price-blind quick estimate (was memory-only).
# `research_max_quick_width` means something different with it, so the directives version is bumped once.
QUICK_STAGE = "scout_v1"
RESEARCH_PIPELINE = "crux_conf_v1"  # crux_v1 + recorded confidence signals (code level drives sizing)
RESEARCH_MAX_WEB_CALLS = 12         # search calls per market (scout + crux queries + gap follow-ups)
RESEARCH_LOCAL_EXTRA_WEB_CALLS = 6  # extra search calls per market, only when the market locale is non-English (local-language queries)
LOCAL_QUERY_ROLES = ("evidence", "comparator", "horizon")  # cruxes that may carry one local-language query
MAX_GAP_ROUNDS = 1                  # gap-analyzer rounds (capped in code)
GAP_MAX_QUERIES = 3                 # follow-up queries one gap round may add
AUDIT_MAX_LINES = 10                # evidence lines the auditor checks per market
CRUX_COUNT = {"full": (5, 8), "lite": (4, 5)}  # (min, max) cruxes per depth
CRUX_MAX_QUERIES = 2                # queries per crux
CRUX_SEARCH_WORKERS = 4             # crux searches run in parallel
DEPTH_FULL_MIN_USD = 25.0           # potential max order below this -> RESEARCH_DEPTH "lite" (fewer cruxes, no audit)
JUDGE_PARTIAL_LINES = 2               # judge input: lines sent for a still-unanswered crux (labelled partial)
JUDGE_LINES_PER_CRUX = 4              # judge input: top evidence lines kept per answered/contradicted crux (quality tier, then recency)
COMPOUND_MAX_CORR = 0.9             # judge-assumed correlation between compound components is clamped to [0, this]
COMPOUND_MAX_COMPONENTS = 4         # components of a compound market (AND / OR); more are ignored
SOURCE_CLASSIFIER_MAX_DOMAINS = 40  # unknown domains sent to the source_classifier per research
# Judge MODEL A/B (role deep_researcher): a stable share of markets is judged by an alternative model, the rest by the
# models.yaml model. Env overrides (orchestrator/config.py): PMBOT_JUDGE_MODEL_AB on|off, PMBOT_JUDGE_MODEL_ALT, PMBOT_JUDGE_MODEL_ALT_SHARE.
JUDGE_MODEL_AB_DEFAULT = "on"
JUDGE_MODEL_ALT_DEFAULT = "openrouter:deepseek/deepseek-v4.1-flash"
JUDGE_MODEL_ALT_SHARE_DEFAULT = 0.6
# Third arm "sonnet": Claude Sonnet via the claude_code provider (Agent SDK, subscription) is BOTH the judge and the web researcher (native web_search/web_fetch).
# Bands on the same hash value: [0, alt share) deepseek, [alt share, alt + sonnet share) sonnet, rest primary.
# Env: PMBOT_JUDGE_MODEL_SONNET, PMBOT_JUDGE_MODEL_SONNET_SHARE (alt + sonnet share must be <= 1).
JUDGE_MODEL_SONNET_DEFAULT = "claude_code:claude-sonnet-5-5"  # Claude Agent SDK on the Claude subscription (CLAUDE_CODE_OAUTH_TOKEN)
JUDGE_MODEL_SONNET_SHARE_DEFAULT = 0.3
CLAUDE_CODE_MAX_CONCURRENT = 2  # concurrent claude_code (subscription) calls, to protect the plan's rate limits
SONNET_ARM_WEB_MAX_USES = 3  # web_search/web_fetch max_uses per web_searcher call in the sonnet arm
SONNET_ARM_WEB_EFFORT = "medium"  # output_config effort for the sonnet arm's web_searcher calls
# Usage cap on the bot's claude_code (Claude subscription) spend, as notional API USD over rolling windows (orchestrator/claude_budget.py).
# ~25% of the owner's weekly plan. Reached -> claude web queries go to gemini and the sonnet judge arm is off (primary judges).
# Env overrides: PMBOT_CLAUDE_WEEKLY_BUDGET_USD, PMBOT_CLAUDE_DAILY_BUDGET_USD.
CLAUDE_WEEKLY_BUDGET_USD = 35.0
CLAUDE_DAILY_BUDGET_USD = 10.0
JUDGE_MODEL_ARM_SALT = "judge_model_arm"  # differs from every other arm/shadow salt so the arms are independent
JUDGE_ARM_MODES = ("ab", "one", "two")  # JUDGE_ARM_MODE: stable per-market A/B, always one judge, always two judges
EVIDENCE_QUALITY_TIERS = ("official", "major", "aggregator", "blog", "unknown")

# Evidence quality: age labels on the bundle the deep researcher sees, and the Brave web backend.
EVIDENCE_STALE_DAYS = 180           # bundle lines older than this are tagged STALE
BRAVE_RESULTS_PER_QUERY = 10        # Brave Web Search results requested per query
BRAVE_FETCH_PAGES = 5               # top results whose pages are fetched and read per query
BRAVE_SEARCH_TIMEOUT_SEC = 15       # per Brave API request
BRAVE_PAGE_TIMEOUT_SEC = 8          # per page fetch
BRAVE_PAGE_MAX_BYTES = 500_000      # download cap per page (the rest is ignored)
BRAVE_PAGE_TEXT_CHARS = 6000        # extracted text per page sent to the extractor
BRAVE_QUERY_WORKERS = 4             # queries searched in parallel
BRAVE_MAX_RETRIES = 3               # retries of one Brave request after HTTP 429
BRAVE_BACKOFF_CAP_SEC = 10.0        # longest single wait after a 429
BRAVE_USER_AGENT = "pmbot-research/1.0"
# Firecrawl web backend (search + scraped markdown in one call; billed per result, so limit = BRAVE_FETCH_PAGES).
FIRECRAWL_RESULTS_PER_QUERY = 5     # search `limit`: each result is scraped, so this equals the pages read per query
FIRECRAWL_SEARCH_TIMEOUT_SEC = 75   # HTTP timeout of one search+scrape request (the API's own timeout is 60 s)
FIRECRAWL_API_TIMEOUT_MS = 60_000   # `timeout` sent in the request body
FIRECRAWL_PAGE_MAX_CHARS = 500_000  # markdown kept per page before the BRAVE_PAGE_TEXT_CHARS cut
FIRECRAWL_MAX_RETRIES = 3           # retries of one request after HTTP 429 / 5xx
FIRECRAWL_BACKOFF_CAP_SEC = 20.0    # longest single wait between retries
GEMINI_QUERY_WORKERS = 4            # gemini backend: one web_searcher call per query, this many in parallel

# Confidence (conf_v1): the code-scored level is a property of the evidence (never of q); it drives sizing.
# Rule v1 in orchestrator/confidence.py. Three signals are recorded on every researched market and compared by Brier.
SIZING_CONFIDENCE_SIGNAL = "code_level"   # the one-line switch: "code_level" | "judge_score" | "width"
CONFIDENCE_WEIGHTS = {"high": 1.0, "medium": 0.5, "low": 0.0}   # shrink = lambda * weight(level); low -> no trade
JUDGE_SCORE_LEVELS = ((8, "high"), (4, "medium"), (1, "low"))   # judge 1-10 score -> level (min score, level)
CONFIDENCE_LOW_SPREAD_MIN = 0.10          # two-judge spread above this -> low
CONFIDENCE_LOW_OFFICIAL_SHARE_MAX = 0.20  # official+major share of source_mix below this -> low
CONFIDENCE_HIGH_OFFICIAL_SHARE_MIN = 0.40 # high needs official+major share at least this
CONFIDENCE_HIGH_SPREAD_MAX = 0.05         # high needs one judge or spread at most this
CONFIDENCE_HIGH_UNANSWERED_MAX = 1        # high needs at most this many unanswered cruxes (and 0 evidence ones)
CONFIDENCE_HIGH_BASE_RATE_N_MIN = 10      # reference_class prior needs base_rate_n at least this for high
CONFIDENCE_HIGH_AUDIT_DROPPED_MAX = 2     # high needs at most this many audit-dropped lines
# Record-only comparison buckets for stats (judge score, range width)
CONFIDENCE_WIDTH_BUCKETS = (0.20, 0.35)   # width < 0.20 / 0.20-0.35 / > 0.35

# Execution Safety
PAPER_TRADE_MODE = True  # If True, execute_polymarket_trade logs the trade but does NOT hit the live API

# Paper-only sizing overrides: looser while PAPER_TRADE_MODE, to collect outcomes faster for
# fit_lambda; live uses LAMBDA / MIN_EDGE.
PAPER_LAMBDA = 0.5
PAPER_MIN_EDGE = 0.03


def effective_lambda() -> float:
    """PAPER_LAMBDA iff PAPER_TRADE_MODE (read at call time), else LAMBDA."""
    return PAPER_LAMBDA if PAPER_TRADE_MODE else LAMBDA


def effective_min_edge() -> float:
    """PAPER_MIN_EDGE iff PAPER_TRADE_MODE (read at call time), else MIN_EDGE."""
    return PAPER_MIN_EDGE if PAPER_TRADE_MODE else MIN_EDGE

# Orchestrator Scheduling (in seconds)
PIPELINE_INTERVAL_SEC = 5 * 3600       # 5 hours
OVERSEER_INTERVAL_SEC = 24 * 3600      # 24 hours (minimum gap between Overseer runs)
DECLINE_COOLDOWN_RUNS = 2               # owner-only: after a declined proposal the same knob/direction is blocked this many Overseer runs
OVERSEER_MAX_INTERVAL_SEC = 604800     # 7 days: the Overseer runs at least this often, even with few new resolutions

# Vault directory paths (relative to workspace root)
VAULT_PATHS = {
    "system": "Vault/00_System/",
    "filters": "Vault/01_Filters/",
    "active": "Vault/02_Active_Research/",
    "trades": "Vault/03_Trades/",
    "post_mortem": "Vault/04_Post_Mortems/",
    "concierge": "Vault/06_Concierge/",
}

# In-place pipeline state keys (filter frontmatter / trade JSON / research frontmatter)
STATUS_KEY = "status"
ERROR_LOG_KEY = "error_log"
STATUS_INACTIVE = "inactive"
BELOW_EDGE_KEY = "below_edge_threshold"
