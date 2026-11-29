"""Firecrawl search + scrape: the raw material for the ``web_extractor`` agent (alternative to Brave).

One request (``POST /v2/search`` with ``scrapeOptions.formats = ["markdown"]``) returns the top results together
with their page markdown, so no separate page fetch is needed. The result is the same :class:`~orchestrator.brave_search.Page`
list the Brave path produces: the URLs of the pages are exactly the citations the code-side guard (``web_filter``) accepts.
Errors raise :class:`FirecrawlError`: HTTP 402 (out of credits) is never retried; 429 and 5xx are, with backoff.
Docs: https://docs.firecrawl.dev/api-reference/endpoint/search
"""

from __future__ import annotations

import logging
import os
import re
import time
from typing import Any

import requests

from config.trading_constants import (
    BRAVE_FETCH_PAGES,
    BRAVE_PAGE_TEXT_CHARS,
    BRAVE_USER_AGENT,
    FIRECRAWL_API_TIMEOUT_MS,
    FIRECRAWL_BACKOFF_CAP_SEC,
    FIRECRAWL_MAX_RETRIES,
    FIRECRAWL_PAGE_MAX_CHARS,
    FIRECRAWL_RESULTS_PER_QUERY,
    FIRECRAWL_SEARCH_TIMEOUT_SEC,
)
from orchestrator import brave_search
from orchestrator.brave_search import Page, keyword_query
from orchestrator.util import truncate_lines

log = logging.getLogger(__name__)

FIRECRAWL_URL = "https://api.firecrawl.dev/v2/search"
API_KEY_ENV = "FIRECRAWL_API_KEY"
_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})

_sleep = time.sleep  # patched in tests


class FirecrawlError(Exception):
    """The Firecrawl request failed (no key, HTTP error incl. 402 no credits, bad body, retries exhausted)."""


def _headers() -> dict[str, str]:
    key = os.environ.get(API_KEY_ENV, "").strip()
    if not key:
        raise FirecrawlError(f"{API_KEY_ENV} is not set")
    return {"Authorization": f"Bearer {key}", "Content-Type": "application/json", "User-Agent": BRAVE_USER_AGENT}


def _retry_wait(resp: Any, attempt: int) -> float:
    try:
        return min(max(float(resp.headers.get("Retry-After")), 0.0), FIRECRAWL_BACKOFF_CAP_SEC)
    except (TypeError, ValueError):
        return min(2.0 ** attempt, FIRECRAWL_BACKOFF_CAP_SEC)


def valid_country(country: Any) -> str | None:
    """Upper-case ISO-2 code, else None (the param is then left out; Firecrawl's default is US)."""
    c = str(country or "").strip().upper()
    return c if re.fullmatch(r"[A-Z]{2}", c) else None


_LANG_ALIASES = {"jp": "ja", "zh-hans": "zh-CN", "zh-hant": "zh-TW", "zh": "zh-CN", "nb": "no"}


def valid_language(lang: Any) -> str | None:
    """A BCP-47-looking language tag for ``scrapeOptions.location.languages``, else None."""
    key = str(lang or "").strip().lower().replace("_", "-")
    key = _LANG_ALIASES.get(key, key)
    return key if re.fullmatch(r"[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})?", key) else None


_DATE_RANGE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})to(\d{4})-(\d{2})-(\d{2})$")
_QDR = {"pd": "qdr:d", "pw": "qdr:w", "pm": "qdr:m", "py": "qdr:y"}


def freshness_to_tbs(freshness: str | None) -> str | None:
    """Brave-style freshness (pd/pw/pm/py or ``YYYY-MM-DDtoYYYY-MM-DD``) as a Firecrawl ``tbs`` value, else None."""
    f = str(freshness or "").strip()
    if f in _QDR:
        return _QDR[f]
    m = _DATE_RANGE_RE.match(f)
    if m:
        y1, m1, d1, y2, m2, d2 = m.groups()
        return f"cdr:1,cd_min:{m1}/{d1}/{y1},cd_max:{m2}/{d2}/{y2}"
    return None


def search(
    query: str, limit: int = FIRECRAWL_RESULTS_PER_QUERY, freshness: str | None = None,
    country: str | None = None, language: str | None = None,
) -> list[dict[str, Any]]:
    """Firecrawl web results (each with scraped ``markdown``) for query; retries 429 / 5xx, never 402.

    ``country`` is the documented top-level param. The API has no top-level search language; ``language`` goes to
    ``scrapeOptions.location.languages`` (page-request language, it does not re-rank results). ``freshness``
    (default: the backtest override) maps to ``tbs``.
    """
    headers = _headers()
    scrape: dict[str, Any] = {"formats": ["markdown"], "onlyMainContent": True}
    body: dict[str, Any] = {
        "query": query[:500], "limit": max(1, limit), "sources": ["web"], "timeout": FIRECRAWL_API_TIMEOUT_MS,
        "scrapeOptions": scrape,
    }
    c, lang = valid_country(country), valid_language(language)
    if c:
        body["country"] = c
    if c or lang:
        scrape["location"] = {**({"country": c} if c else {}), **({"languages": [lang]} if lang else {})}
    tbs = freshness_to_tbs(freshness or brave_search._FRESHNESS_OVERRIDE)
    if tbs:
        body["tbs"] = tbs
    for attempt in range(FIRECRAWL_MAX_RETRIES + 1):
        try:
            resp = requests.post(FIRECRAWL_URL, headers=headers, json=body, timeout=FIRECRAWL_SEARCH_TIMEOUT_SEC)
        except requests.RequestException as exc:
            raise FirecrawlError(f"request failed: {exc}") from exc
        if resp.status_code in _RETRY_STATUSES and attempt < FIRECRAWL_MAX_RETRIES:
            wait = _retry_wait(resp, attempt)
            log.warning("[FIRECRAWL] HTTP %s; waiting %.1fs (attempt %d)", resp.status_code, wait, attempt + 1)
            _sleep(wait)
            continue
        if resp.status_code == 402:
            raise FirecrawlError("HTTP 402 (out of credits)")
        if resp.status_code != 200:
            raise FirecrawlError(f"HTTP {resp.status_code}")
        try:
            payload = resp.json() or {}
        except ValueError as exc:
            raise FirecrawlError(f"bad JSON: {exc}") from exc
        if payload.get("success") is False:
            raise FirecrawlError(f"unsuccessful response: {str(payload.get('error') or payload.get('warning'))[:120]}")
        data = payload.get("data")
        results = data.get("web") if isinstance(data, dict) else data
        return [r for r in results or [] if isinstance(r, dict) and r.get("url")]
    raise FirecrawlError("unreachable")  # pragma: no cover


def _build_page(result: dict[str, Any]) -> Page | None:
    markdown = str(result.get("markdown") or "").strip()[:FIRECRAWL_PAGE_MAX_CHARS]
    text = markdown or str(result.get("description") or "").strip()  # no scrape: the search snippet, like Brave
    if not text:
        return None
    meta = result.get("metadata") if isinstance(result.get("metadata"), dict) else {}
    age = next((str(meta[k]) for k in ("publishedTime", "article:published_time", "datePublished") if meta.get(k)), None)
    return Page(
        url=str(result["url"]),
        title=str(result.get("title") or meta.get("title") or ""),
        page_age=brave_search._page_age_date(age),
        text=truncate_lines(text, BRAVE_PAGE_TEXT_CHARS),
        fetched=bool(markdown),
    )


def search_pages(
    query: str, fetch_pages: int = BRAVE_FETCH_PAGES, freshness: str | None = None,
    country: str | None = None, search_lang: str | None = None,
) -> list[Page]:
    """Search + scrape ``query`` (keyword form, like Brave) and return up to ``fetch_pages`` pages; raises :class:`FirecrawlError`.

    ``limit`` equals ``fetch_pages``, so credits are only spent on pages we read.
    """
    results = search(keyword_query(query), limit=fetch_pages, freshness=freshness, country=country, language=search_lang)
    pages = (_build_page(r) for r in results[: max(0, fetch_pages)])
    return [p for p in pages if p is not None]


__all__ = ["FirecrawlError", "search", "search_pages", "freshness_to_tbs", "valid_country", "valid_language"]
