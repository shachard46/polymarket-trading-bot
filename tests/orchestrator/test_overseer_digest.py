"""Stage 3 task 7: Overseer digest and details builders, on hand-built rows (no network)."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from obsidian_utils.schemas import EvidencePoint, Hypothesis, Notebook, SliceSpec, TestSpec
from orchestrator import notebook as nbk
from orchestrator import overseer_digest as od

T = "2026-12-01T00:00:00+00:00"
T_RES = "2026-12-30T00:00:00+00:00"
NOW = datetime(2026, 12, 5, tzinfo=timezone.utc)


def fr(m, p, q, y, ts=T, event=None, **kw):
    return [
        {"market_id": m, "stage": "below_edge", "ts": ts, "p": p, "q": q, "event_id": event or m, **kw},
        {"market_id": m, "stage": "resolution", "outcome_yes": y, "ts": T_RES},
    ]


def many(cat, n, good=True, prefix=None, **kw):
    """n full-research markets in one category; ``good`` = our p closer to the outcome than q."""
    rows = []
    for i in range(n):
        y = i % 2
        j = 0.03 * (i % 5)  # jitter so the CI has width
        p = (0.9 - j if y else 0.1 + j) if good else (0.1 + j if y else 0.9 - j)
        rows += fr(f"{prefix or cat}{i}", p, 0.5, y, category_group=cat, **kw)
    return rows


def test_digest_ranks_by_signal_to_noise():
    rows = many("crypto", 12, good=True) + many("sports", 12, good=False)
    d = od.build_digest(rows, [], Notebook(), NOW)
    pats = d["patterns"]
    assert pats
    snr = [abs(p["effect"]) / (p["ci_high"] - p["ci_low"]) for p in pats]
    assert snr == sorted(snr, reverse=True)
    assert len(pats) <= 15
    assert {"label", "test", "effect", "ci_low", "ci_high", "effect_kind", "n_markets", "n_clusters", "era"} <= set(pats[0])
    assert "knobs" in d and "coverage" in d and "notebook" in d


def test_digest_skips_small_clusters():
    rows = many("crypto", 4) + many("sports", 12)
    d = od.build_digest(rows, [], Notebook(), NOW)
    assert d["patterns"]
    assert all(p["n_clusters"] >= 5 for p in d["patterns"])
    assert not any(p["test"]["slice"].get("category_group") == "crypto" for p in d["patterns"])


def test_digest_size_cap(monkeypatch):
    rows = []
    for c in range(12):
        rows += many(f"cat{c}", 10, good=c % 2 == 0)
    monkeypatch.setattr(od, "DIGEST_MAX_BYTES", 2500)
    d = od.build_digest(rows, [], Notebook(), NOW)
    assert len(json.dumps(d)) <= 2500
    assert d["warnings"] and any("pattern" in w for w in d["warnings"])


def test_digest_patterns_carry_valid_test():
    rows = many("crypto", 12) + many("sports", 12, good=False)
    pw = [{"market_id": f"crypto{i}", "event_id": f"crypto{i}", "group": "full_research", "era": "scout_quick",
           "anchor_ts": T, "checkpoint": cp, "toward": 0.02 * (i % 5), "big_move": False, "noisy": False, "q0": 0.5}
          for i in range(12) for cp in ("3d", "7d")]
    d = od.build_digest(rows, pw, Notebook(), NOW)
    assert d["patterns"]
    for p in d["patterns"]:
        spec = TestSpec.model_validate(p["test"])
        assert nbk.test_problem(spec) is None
    assert any(p["effect_kind"] == "toward" for p in d["patterns"])


def test_digest_notebook_entries():
    h = Hypothesis(id="h1", statement="s", test=TestSpec(kind="model_vs_market"), created_run="r1",
                   history=[EvidencePoint(run_id=f"r{i}", run_at=T, n_markets=9, n_clusters=9) for i in range(5)])
    d = od.build_digest([], [], Notebook(hypotheses=[h], runs=["r1"]), NOW)
    e = d["notebook"][0]
    assert e["id"] == "h1" and len(e["last_points"]) == 3 and e["meets_floor"] is True


class FakeVault:
    def __init__(self, tmp: Path, mortems: dict[str, str]):
        d = tmp / "pm"
        d.mkdir()
        for m, t in mortems.items():
            (d / f"{m}.md").write_text(t, encoding="utf-8")
        self._d = d

    def iter_post_mortems(self):
        return sorted(self._d.glob("*.md"))


def test_details_caps_and_warning(tmp_path, caplog, monkeypatch):
    rows = many("crypto", 40, title="T")
    vault = FakeVault(tmp_path, {f"crypto{i}": "x" * 5000 for i in range(6)})
    reqs = [{"slice": {"category_group": "crypto"}, "why": "w"} for _ in range(7)]
    with caplog.at_level(logging.WARNING):
        out = od.build_details(reqs, rows, [], vault, "")
    assert len(out["slices"]) == 5
    s = out["slices"][0]
    assert len(s["markets"]) == 25
    assert len(s["post_mortems"]) == 3 and all(len(x["excerpt"]) <= 2048 for x in s["post_mortems"])
    assert out["warnings"]
    monkeypatch.setattr(od, "DETAILS_MAX_BYTES", 3000)
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        small = od.build_details(reqs[:1], rows, [], vault, "")
    assert len(json.dumps(small)) <= 3000
    assert any("cut" in r.message for r in caplog.records)


def test_details_titles_from_offers_with_fallback(tmp_path):
    out_dir = tmp_path / "c" / "outbox"
    out_dir.mkdir(parents=True)
    (out_dir / "offer-crux0-1.json").write_text(json.dumps({"market_id": "crux0", "question": "Will X?"}))
    vault = FakeVault(tmp_path, {})
    vault._dirs = {"concierge": tmp_path / "c"}
    rows = many("crux", 3)
    out = od.build_details([{"slice": {"category_group": "crux"}}], rows, [], vault, "")
    titles = {m["market_id"]: m["title"] for m in out["slices"][0]["markets"]}
    assert titles["crux0"] == "Will X?" and titles["crux1"] == "crux1"


def test_details_unknown_section_ignored_with_note(tmp_path):
    md = "# Stats\n\n## Alpha\nalpha text\n\n## Beta\nbeta text\n"
    out = od.build_details([{"section": "Alpha"}, {"section": "Nope"}], [], [], FakeVault(tmp_path, {}), md)
    assert out["stats_sections"] == {"Alpha": "## Alpha\nalpha text"}
    assert any("Nope" in w for w in out["warnings"])


def test_ledger_rows_carry_market_title(tmp_path, monkeypatch):
    from obsidian_utils import ObsidianManager
    from orchestrator import ledger, loop, polymarket_api, scraper
    from orchestrator.phases import common, p3_evidence
    from orchestrator.scraper import MarketRow

    assert common._ledger_market_fields({"market_title": "Will X?"})["market_title"] == "Will X?"
    assert common._ledger_market_fields({})["market_title"] is None
    monkeypatch.setenv("PMBOT_MODE", "stub")
    monkeypatch.setenv("PMBOT_VAULT_PATH", str(tmp_path))
    md = {"yes_price": 0.4, "no_price": 0.6, "volume": 1000.0, "liquidity": 20000.0, "days_to_resolution": 30}
    rows = {
        "ok1": MarketRow(market_id="ok1", market_title="Will ok1 happen?", market_description="d", market_data={**md, "yes_price": 0.26, "no_price": 0.74}),
        "far": MarketRow(market_id="far", market_title="Will far happen?", market_description="d", market_data={**md, "days_to_resolution": 300}),
    }
    monkeypatch.setattr(scraper, "fetch_target_markets", lambda knobs=None, vault=None: list(rows.values()))
    monkeypatch.setattr(scraper, "fetch_market_row", lambda mid: rows.get(mid))
    monkeypatch.setattr(scraper, "fetch_resolution", lambda mid: None)
    monkeypatch.setattr(polymarket_api, "fetch_holder_concentration", lambda cid: None)
    monkeypatch.setattr(p3_evidence, "fetch_research_bundle",
                        lambda qs: [{"query": q, "research_data": "d", "error": None} for q in qs])
    vault = ObsidianManager()
    vault.cold_start_protocol()
    loop.run_pipeline_tick(vault)
    loop.run_pipeline_tick(vault)
    led = list(ledger.iter_rows(vault))
    far = [r for r in led if r["market_id"] == "far" and r["stage"] == "gate_reject"]
    full = [r for r in led if r["market_id"] == "ok1" and r["stage"] == "traded"]
    assert far and far[0]["market_title"] == "Will far happen?"
    assert full and full[0]["market_title"] == "Will ok1 happen?"
