"""Category normalisation: raw Gamma / triage category or tag label -> fixed ``category_group``."""
from __future__ import annotations

import re

CATEGORY_GROUPS = (
    "elections", "macro_fed", "geopolitics", "crypto", "sports", "culture", "tech_ai", "business", "other",
)

# Tag labels Gamma puts on almost every event; never informative as a category.
GENERIC_TAG_LABELS = frozenset({"all", "featured", "trending", "new", "hide from new", "recurring", "rewards"})

# Ordered: first group with a matching keyword wins (more specific groups first).
_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("elections", ("election", "politic", "president", "senate", "congress", "governor", "primar", "ballot",
                   "vote", "mayor", "parliament", "referendum", "trump", "biden")),
    ("macro_fed", ("fed", "federal reserve", "fomc", "interest rate", "rate cut", "inflation", "cpi",
                   "gdp", "recession", "unemployment", "jobs report", "treasury", "macro", "economy", "economic")),
    ("geopolitics", ("geopolitic", "war", "ukraine", "russia", "israel", "gaza", "iran", "china", "taiwan",
                     "ceasefire", "nato", "sanction", "middle east", "military")),
    ("crypto", ("crypto", "bitcoin", "btc", "ethereum", "eth", "solana", "token", "defi", "stablecoin", "nft")),
    ("sports", ("sport", "nba", "nfl", "mlb", "nhl", "soccer", "football", "tennis", "golf", "ufc", "f1",
                "formula 1", "olympic", "world cup", "premier league", "champions league", "cricket", "boxing")),
    ("tech_ai", ("tech", "ai", "openai", "artificial intelligence", "chatgpt", "gpt", "anthropic", "nvidia",
                 "spacex", "software", "science", "space", "elon", "musk", "xai")),
    ("business", ("business", "compan", "earnings", "stock", "ipo", "merger", "acquisition", "ceo", "finance",
                  "market cap", "tesla", "apple", "amazon")),
    ("culture", ("culture", "pop", "movie", "film", "music", "celebrity", "oscar", "grammy", "award", "tv",
                 "entertainment", "tiktok", "youtube", "mrbeast", "twitter", "tweet", "weather", "climate",
                 "box office", "mention", "streaming", "netflix", "album", "eurovision")),
)


def _matches(word_list: list[str], text: str, kw: str) -> bool:
    kw = kw.strip()
    if " " in kw or "-" in kw:
        return kw in text
    if len(kw) < 4:  # short keywords must be a whole word (no "war" in "software")
        return kw in word_list
    return any(w.startswith(kw) for w in word_list)


def normalize_category(raw: str | None) -> str:
    """Map a raw category/tag label to one of ``CATEGORY_GROUPS``; ``other`` when empty or unrecognised.

    Multi-word phrases are checked across all groups first ("world cup" is sports), then single words in
    group order.
    """
    if not isinstance(raw, str) or not raw.strip():
        return "other"
    text = raw.strip().lower()
    words = re.findall(r"[a-z0-9]+", text)
    for phrases in (True, False):
        for group, kws in _KEYWORDS:
            for kw in kws:
                if (" " in kw or "-" in kw) == phrases and _matches(words, text, kw):
                    return group
    return "other"


def first_specific_tag(*tag_lists: object) -> str | None:
    """Best label from Gamma ``tags`` lists (``[{id,label,slug,...}]``).

    The first non-generic label that maps to a real group; if none maps, the first non-generic label
    (raw category, group ``other``); ``None`` when there is no usable tag.
    """
    labels: list[str] = []
    for tags in tag_lists:
        if not isinstance(tags, list):
            continue
        for tag in tags:
            label = (tag.get("label") or tag.get("slug")) if isinstance(tag, dict) else tag
            if isinstance(label, str) and label.strip() and label.strip().lower() not in GENERIC_TAG_LABELS:
                labels.append(label.strip())
    for label in labels:
        if normalize_category(label) != "other":
            return label
    return labels[0] if labels else None
