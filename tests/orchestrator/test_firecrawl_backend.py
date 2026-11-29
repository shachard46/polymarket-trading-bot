"""Firecrawl web backend: search+scrape -> extractor rows, 402/429 handling, locale, backend selection. No network."""

from __future__ import annotations

import pytest

from orchestrator import brave_search, config, evidence, firecrawl_search
from orchestrator.web_filter import NOT_FOUND

TODAY = "2026-11-20"


class FakeResp:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code, self._body, self.headers = status, body, headers or {}

    def json(self):
        return self._body


RESULTS = [
    {"url": "https://a.org/1", "title": "A", "description": "snip", "markdown": "Pollsters said 42%.",
     "metadata": {"publishedTime": "2026-11-10T08:00:00Z"}},
    {"url": "https://b.org/2", "title": "B", "description": "only a snippet", "markdown": ""},
    {"url": "https://c.org/3", "title": "C", "description": "", "markdown": ""},  # nothing: dropped
]


def _fake_post(monkeypatch, resp, seen=None):
    monkeypatch.setenv("FIRECRAWL_API_KEY", "k")
    monkeypatch.setattr(config, "web_backend", lambda: config.WEB_BACKEND_FIRECRAWL)
    monkeypatch.setattr(firecrawl_search, "_sleep", lambda s: None)

    def post(url, **kw):
        if seen is not None:
            seen.append((url, kw))
        r = resp.pop(0) if isinstance(resp, list) else resp
        return r

    monkeypatch.setattr(firecrawl_search.requests, "post", post)


def _ok(results):
    return FakeResp(200, {"success": True, "data": {"web": results}})


def test_search_scrape_rows_kept_with_citations(monkeypatch, tmp_path):
    monkeypatch.setenv("PMBOT_VAULT_PATH", str(tmp_path))
    seen = []
    _fake_post(monkeypatch, _ok(RESULTS), seen)
    payloads = []

    def runner(role, payload):
        payloads.append((role, payload))
        return {"results": [{"query": payload["query"], "research_data": (
            "- poll 42% | https://a.org/1 | unknown\n- invented | https://invented.org/z | 2026-01-01"), "error": None}]}

    rows = evidence.fetch_web_rows(runner, "m", ["What did polls show? (as of 2026-11-19)"], TODAY)
    url, kw = seen[0]
    assert url == firecrawl_search.FIRECRAWL_URL and kw["headers"]["Authorization"] == "Bearer k"
    assert kw["json"]["query"] == "polls show" and kw["json"]["limit"] == 5
    assert kw["json"]["scrapeOptions"]["formats"] == ["markdown"]
    role, pl = payloads[0]
    assert role == "web_extractor"
    assert [p["url"] for p in pl["pages"]] == ["https://a.org/1", "https://b.org/2"]  # empty page dropped
    assert pl["pages"][0]["page_age"] == "2026-11-10" and "Pollsters said 42%" in pl["pages"][0]["text"]
    assert rows[0]["research_data"] == "- poll 42% | https://a.org/1 | 2026-11-10"  # invented URL dropped
    assert evidence._backend_label(["firecrawl"]) == "firecrawl"
    assert evidence._backend_label(["firecrawl", "gemini"]) == "firecrawl+gemini(fallback=1)"


def test_no_results_is_not_found_without_extractor(monkeypatch):
    _fake_post(monkeypatch, _ok([]))
    rows = evidence.fetch_web_rows(lambda r, p: pytest.fail("extractor must not run"), "m", ["q"], TODAY)
    assert rows[0]["research_data"] == NOT_FOUND and rows[0]["error"] is None


def test_402_not_retried_and_falls_back_to_gemini(monkeypatch):
    calls = []
    _fake_post(monkeypatch, FakeResp(402, {"error": "Payment required"}), calls)
    roles = []

    def runner(role, payload):
        roles.append(role)
        return {"results": [{"query": payload["queries"][0], "research_data": "- a | https://x.org | unknown", "error": None}]}

    rows = evidence.fetch_web_rows(runner, "m", ["q1", "q2"], TODAY)
    assert roles == ["web_searcher", "web_searcher"] and evidence.rows_usable(rows)
    assert len(calls) == 2  # one request per query, no retry on 402
    with pytest.raises(firecrawl_search.FirecrawlError, match="402"):
        firecrawl_search.search("q")


def test_429_and_5xx_retry_then_succeed_or_fail(monkeypatch):
    sleeps = []
    _fake_post(monkeypatch, [FakeResp(429, headers={"Retry-After": "2"}), FakeResp(503), _ok(RESULTS)])
    monkeypatch.setattr(firecrawl_search, "_sleep", sleeps.append)
    assert len(firecrawl_search.search("q")) == 3 and sleeps[0] == 2.0 and len(sleeps) == 2
    _fake_post(monkeypatch, FakeResp(429))
    with pytest.raises(firecrawl_search.FirecrawlError, match="429"):
        firecrawl_search.search("q")
    monkeypatch.delenv("FIRECRAWL_API_KEY")
    with pytest.raises(firecrawl_search.FirecrawlError, match="not set"):
        firecrawl_search.search("q")


def test_locale_and_freshness_params(monkeypatch):
    seen = []
    _fake_post(monkeypatch, _ok([]), seen)
    firecrawl_search.search("q", country="tw", language="zh-hant")
    firecrawl_search.search("q", country="ZZZ", language="not a lang!")
    firecrawl_search.search("q")
    firecrawl_search.search("q", freshness="pw")
    with brave_search.freshness_override("2026-01-01to2026-02-01"):
        firecrawl_search.search("q")
    b = [kw["json"] for _, kw in seen]
    assert b[0]["country"] == "TW" and b[0]["scrapeOptions"]["location"] == {"country": "TW", "languages": ["zh-TW"]}
    assert "country" not in b[1] and "location" not in b[1]["scrapeOptions"]
    assert "country" not in b[2] and "tbs" not in b[2]
    assert b[3]["tbs"] == "qdr:w" and b[4]["tbs"] == "cdr:1,cd_min:01/01/2026,cd_max:02/01/2026"


def test_locale_reaches_search_pages(monkeypatch):
    calls = []
    monkeypatch.setattr(firecrawl_search, "search_pages", lambda q, **kw: calls.append(kw) or [])
    evidence._firecrawl_one(lambda r, p: None, "m", "q", TODAY)
    evidence._firecrawl_one(lambda r, p: None, "m", "q", TODAY, {"country": "TW", "language": "zh-hant"})
    assert calls == [{}, {"country": "TW", "search_lang": "zh-hant"}]


def test_fetch_pages_limit(monkeypatch):
    seen = []
    _fake_post(monkeypatch, _ok([{"url": f"https://s{i}.org/", "markdown": "t"} for i in range(8)]), seen)
    assert len(firecrawl_search.search_pages("q", 3)) == 3 and seen[0][1]["json"]["limit"] == 3


def test_web_backend_precedence(monkeypatch):
    monkeypatch.setenv("FIRECRAWL_API_KEY", "f")
    monkeypatch.setenv("BRAVE_API_KEY", "b")
    assert config.web_backend() == "gemini"  # stub mode never goes to the network
    monkeypatch.setenv("PMBOT_MODE", "live")
    assert config.web_backend() == "firecrawl"  # beats brave when both keys exist
    monkeypatch.delenv("FIRECRAWL_API_KEY")
    assert config.web_backend() == "brave"
    monkeypatch.setenv("PMBOT_WEB_BACKEND", "firecrawl")
    assert config.web_backend() == "gemini"  # explicit firecrawl without a key falls back
    monkeypatch.setenv("FIRECRAWL_API_KEY", "f")
    assert config.web_backend() == "firecrawl"
    monkeypatch.setenv("PMBOT_WEB_BACKEND", "brave")
    assert config.web_backend() == "brave"
    monkeypatch.setenv("PMBOT_WEB_BACKEND", "gemini")
    assert config.web_backend() == "gemini"
    monkeypatch.delenv("PMBOT_WEB_BACKEND")
    monkeypatch.delenv("BRAVE_API_KEY")
    monkeypatch.delenv("FIRECRAWL_API_KEY")
    assert config.web_backend() == "gemini"
