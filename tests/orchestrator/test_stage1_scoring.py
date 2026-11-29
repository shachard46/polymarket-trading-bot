"""Stage 1 (blueprint 001) package B: scoring groups, cluster CIs, paired auto-revert, Overseer payload."""

from __future__ import annotations

import logging

import pytest

from config.trading_constants import AUTO_REVERT_MIN_SCORED
from orchestrator import ledger, phases, stats
from orchestrator.config import DEFAULT_OVERSEER_MIN_NEW_RESOLVED
from orchestrator.phases import p6_overseer
from orchestrator.stats import bootstrap_diff_ci, bootstrap_two_sample_diff_ci, scoring_group
from tests.orchestrator.test_learning_loop import (  # noqa: F401  (vault is a fixture)
    Overseer, add_resolutions, doc, fm_of, vault, write,
)

T_OLD = "2026-11-18T00:00:00+00:00"   # era old
T_CRUX = "2026-11-20T00:00:00+00:00"  # era crux_v1
T_FIX = "2026-11-23T00:00:00+00:00"   # era judge_fix


def row(m, stage, ts=T_FIX, **kw):
    return {"market_id": m, "stage": stage, "ts": ts, **kw}


def res(m, y=1, ts="2026-12-30T00:00:00+00:00"):
    return {"market_id": m, "stage": "resolution", "outcome_yes": y, "ts": ts}


# --- scoring_group ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("stage,reason,expected", [
    ("gate_reject", "concentrated", "gate_reject:concentrated"),
    ("gate_reject", "wide_spread", "gate_reject:wide_spread"),
    ("triage_reject", "not_researchable", "triage_reject"),
    ("research_skip", "no_divergence", "quick_skip"),
    ("research_skip", "sample_disagreement", "full_research"),
    ("research_skip", "probable_misread", "full_research"),
    ("research_skip", None, "full_research"),
    ("below_edge", "min_order", "full_research"),
    ("traded", None, "full_research"),
    ("offer_pending", None, "full_research"),
    ("offer_approved", None, "full_research"),
    ("offer_declined", None, "full_research"),
    ("offer_expired", None, "full_research"),
    ("offer_stale", None, "full_research"),
    ("shadow_research", None, "shadow"),
    ("triage_shadow", None, "shadow"),
    ("shadow_failed", None, "shadow"),
    ("signal_coverage", None, "system"),
    ("arb_opportunity", None, "system"),
    ("user_vote", None, "system"),
    ("post_mortem", None, "system"),
    ("resolution", None, "system"),
])
def test_scoring_group_every_stage(stage, reason, expected):
    assert scoring_group({"stage": stage, "reason": reason}) == expected


# --- dedupe by ts, q_research -------------------------------------------------------------------------------------


def test_latest_scored_picks_latest_by_ts_not_file_order():
    rows = [
        row("a", "below_edge", ts="2026-11-23T10:00:00+00:00", p=0.9, q=0.5),  # newer, earlier in the file
        row("a", "below_edge", ts="2026-11-23T09:00:00+00:00", p=0.1, q=0.5),  # older, later in the file
        res("a"),
    ]
    assert stats.scored_triples(rows) == [(0.9, 0.5, 1)]


def test_rows_after_resolution_are_not_scored():
    rows = [
        row("a", "below_edge", ts="2026-11-23T10:00:00+00:00", p=0.9, q=0.5),
        row("a", "below_edge", ts="2027-01-01T00:00:00+00:00", p=0.1, q=0.5),  # after the resolution
        res("a"),
    ]
    assert stats.scored_triples(rows) == [(0.9, 0.5, 1)]


def test_one_market_one_score_per_group():
    rows = [
        row("a", "research_skip", reason="no_divergence", ts="2026-11-23T08:00:00+00:00", p=0.5, q=0.5),
        row("a", "traded", ts="2026-11-23T09:00:00+00:00", p=0.8, q=0.4, q_research=0.4),
        res("a"),
    ]
    assert stats.scored_triples(rows) == [(0.8, 0.4, 1)]  # headline = full research only
    mvm = stats.model_vs_market(rows)["all"]
    assert mvm["full_research"]["n"] == 1 and mvm["quick_skip"]["n"] == 1


def test_q_research_used_for_brier_q():
    rows = [row("a", "traded", p=0.8, q=0.95, q_research=0.5), res("a")]
    assert stats.scored_triples(rows) == [(0.8, 0.5, 1)]
    s = stats.compute_stats(rows)
    assert s["brier_q"] == pytest.approx(0.25)
    g = stats.model_vs_market(rows)["all"]["full_research"]
    assert g["brier_q"] == pytest.approx(0.25)
    # without q_research the row's q is used
    rows2 = [row("a", "traded", p=0.8, q=0.95), res("a")]
    assert stats.scored_triples(rows2) == [(0.8, 0.95, 1)]


# --- cluster bootstrap ----------------------------------------------------------------------------------------------


def test_cluster_bootstrap_siblings_widen_ci():
    triples, clusters = [], []
    for k in range(10):  # 10 events, two identical sibling markets each
        t = (0.9, 0.5, 1) if k % 2 else (0.1, 0.5, 1)
        triples += [t, t]
        clusters += [f"e{k}", f"e{k}"]
    lo_i, hi_i = bootstrap_diff_ci(triples)
    lo_c, hi_c = bootstrap_diff_ci(triples, clusters)
    assert (hi_c - lo_c) > (hi_i - lo_i)
    assert bootstrap_diff_ci(triples, clusters) == (lo_c, hi_c)  # deterministic
    assert bootstrap_diff_ci(triples, list(range(len(triples)))) == (lo_i, hi_i)  # singleton clusters == rows


def test_two_sample_ci_separates_and_straddles():
    lo, hi = bootstrap_two_sample_diff_ci([0.3] * 30, [0.0] * 30)
    assert lo == pytest.approx(0.3) and hi == pytest.approx(0.3)
    a = [0.75] * 9 + [-0.25] * 21
    lo, hi = bootstrap_two_sample_diff_ci(a, [0.0] * 30)
    assert lo < 0 < hi


def test_model_vs_market_cluster_n_and_era_split():
    rows = [
        row("a", "traded", ts=T_CRUX, p=0.9, q=0.5, event_id="e1"),
        row("b", "traded", ts=T_CRUX, p=0.9, q=0.5, event_id="e1"),
        row("c", "below_edge", ts=T_FIX, p=0.2, q=0.5, event_id="e2"),
        row("d", "gate_reject", ts=T_FIX, reason="concentrated", q=0.3),
        *[res(m, y) for m, y in (("a", 1), ("b", 1), ("c", 0), ("d", 0))],
    ]
    out = stats.model_vs_market(rows)
    assert out["current_era"] == "judge_fix"
    assert out["all"]["full_research"]["n"] == 3 and out["all"]["full_research"]["clusters"] == 2
    assert out["current"]["full_research"]["n"] == 1
    assert out["all"]["gate_reject:concentrated"]["brier_q"] == pytest.approx(0.09)
    assert out["all"]["gate_reject:concentrated"]["ci"] is None  # no p
    assert stats.brier_by_era(rows)["crux_v1"][0] == 2


def test_brier_by_category_group():
    rows = [row("a", "traded", p=0.9, q=0.5, category_group="crypto"), res("a"),
            row("b", "traded", p=0.9, q=0.5), res("b")]
    out = stats.brier_by_category_group(rows)
    assert out["crypto"][0] == 1 and out["unknown"][0] == 1


# --- auto-revert --------------------------------------------------------------------------------------------------


def _version_rows(vault, version, ps, prefix, q=0.5):
    for i, p in enumerate(ps):
        mid = f"{prefix}{i}"
        ledger.record(vault, mid, "below_edge", p=p, q=q, directive_version=version)
        ledger.record_resolution(vault, mid, 1, "Yes", None)


def test_auto_revert_when_worse_and_ci_excludes_zero(vault, caplog):
    write(vault, doc(research_max_q_gap=0.36))  # v2
    _version_rows(vault, 1, [0.9] * AUTO_REVERT_MIN_SCORED, "good")
    _version_rows(vault, 2, [0.6] * AUTO_REVERT_MIN_SCORED, "bad")
    run = Overseer()
    with caplog.at_level("ERROR"):
        phases.phase6_macro_learning_loop(vault, runner=run)
    assert run.payloads == [] and "AUTO-REVERTED" in caplog.text and "excludes 0" in caplog.text


def test_no_revert_when_worse_but_ci_includes_zero(vault, caplog):
    write(vault, doc(research_max_q_gap=0.36))
    n = AUTO_REVERT_MIN_SCORED
    _version_rows(vault, 1, [0.5] * n, "prev")  # paired diff 0
    _version_rows(vault, 2, [0.0] * 9 + [1.0] * (n - 9), "cur")  # mean paired diff +0.05, huge spread
    with caplog.at_level("INFO"):
        phases.phase6_macro_learning_loop(vault, runner=Overseer())
    assert "AUTO-REVERTED" not in caplog.text and "includes 0" in caplog.text
    assert vault.latest_directives_version() == 2


def test_no_revert_when_current_is_better_paired_even_if_raw_brier_worse(vault, caplog):
    write(vault, doc(research_max_q_gap=0.36))
    n = AUTO_REVERT_MIN_SCORED
    # v1: market easy (q 0.95), model p 0.9 -> raw Brier(p) 0.01 but paired diff +0.0075.
    _version_rows(vault, 1, [0.9] * n, "prev", q=0.95)
    # v2: market hard (q 0.3), model p 0.6 -> raw Brier(p) 0.16 (worse) but paired diff -0.33 (better).
    _version_rows(vault, 2, [0.6] * n, "cur", q=0.3)
    with caplog.at_level("ERROR"):
        phases.phase6_macro_learning_loop(vault, runner=Overseer())
    assert "AUTO-REVERTED" not in caplog.text and vault.latest_directives_version() == 2


def test_auto_revert_ignores_non_full_research_rows(vault):
    write(vault, doc(research_max_q_gap=0.36))
    for i in range(AUTO_REVERT_MIN_SCORED):  # quick skips with a bad p must not count
        ledger.record(vault, f"q{i}", "research_skip", reason="no_divergence", p=0.0, q=0.5, directive_version=2)
        ledger.record_resolution(vault, f"q{i}", 1, "Yes", None)
    assert stats.brier_by_directive_version(list(ledger.iter_rows(vault))) == {}


# --- Overseer trigger and payload -----------------------------------------------------------------------------------


def test_trigger_counts_unique_markets(vault):
    run = Overseer()
    n = DEFAULT_OVERSEER_MIN_NEW_RESOLVED
    add_resolutions(vault, n // 2)
    add_resolutions(vault, n // 2)  # same ids again: n resolution rows, n/2 markets
    phases.phase6_macro_learning_loop(vault, runner=run)
    assert run.payloads == []
    add_resolutions(vault, n // 2, "extra")
    phases.phase6_macro_learning_loop(vault, runner=run)
    assert len(run.payloads) == 1
    assert fm_of(vault)["last_overseer_ledger_count"] == n


def test_old_row_count_meta_does_not_trigger(vault):
    n = DEFAULT_OVERSEER_MIN_NEW_RESOLVED
    add_resolutions(vault, n + 5)
    add_resolutions(vault, n + 5)  # 2(n+5) rows, n+5 markets
    from datetime import datetime, timedelta, timezone  # 2 days ago: past the 24h gap, inside the weekly one
    vault.patch_directives_frontmatter({"last_overseer_ledger_count": 2 * (n + 5), "last_overseer_at": (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()})
    run = Overseer()
    phases.phase6_macro_learning_loop(vault, runner=run)
    assert run.payloads == []


def test_resolved_by_kind_new_and_all_time(vault):
    n = DEFAULT_OVERSEER_MIN_NEW_RESOLVED
    for i in range(n - 10):
        ledger.record(vault, f"f{i}", "traded", p=0.6, q=0.5)
        ledger.record_resolution(vault, f"f{i}", 1, "Yes", None)
    for i in range(10):
        ledger.record(vault, f"g{i}", "gate_reject", reason="concentrated", q=0.5)
        ledger.record_resolution(vault, f"g{i}", 0, "No", None)
    run = Overseer()
    phases.phase6_macro_learning_loop(vault, runner=run)
    first = {"full_research": n - 10, "gate_reject:concentrated": 10}
    assert run.payloads[0]["resolved_by_kind"] == {"new_since_last_run": first, "all_time": first}
    for i in range(n):
        ledger.record(vault, f"t{i}", "triage_reject", reason="not_researchable", q=0.5)
        ledger.record_resolution(vault, f"t{i}", 0, "No", None)
    vault.patch_directives_frontmatter({"last_overseer_at": "2020-01-01T00:00:00+00:00"})
    phases.phase6_macro_learning_loop(vault, runner=run)
    rbk = run.payloads[1]["resolved_by_kind"]
    assert rbk["new_since_last_run"] == {"triage_reject": n}
    assert rbk["all_time"] == {**first, "triage_reject": n}


def test_stats_cap_warns_with_dropped_sections(caplog, monkeypatch):
    monkeypatch.setattr(p6_overseer, "OVERSEER_STATS_MAX_CHARS", 300)
    md = "# Stats\n\n## Model vs market\n\n" + "x" * 200 + "\n\n## Offers\n\n" + "y" * 200 + "\n\n## Cost per researched market\n\n" + "z" * 50
    with caplog.at_level(logging.WARNING):
        out = p6_overseer._cap_stats(md)
    assert len(out) == 300
    assert "Cost per researched market" in caplog.text and "Offers" in caplog.text
    assert "Model vs market" not in caplog.text
    caplog.clear()
    monkeypatch.setattr(p6_overseer, "OVERSEER_STATS_MAX_CHARS", 10_000)
    with caplog.at_level(logging.WARNING):
        assert p6_overseer._cap_stats(md) == md
    assert caplog.text == ""


def test_default_stats_cap_is_120kb():
    assert p6_overseer.OVERSEER_STATS_MAX_CHARS == 120_000


def test_cost_per_market_table_is_last():
    usage = [{"ts": "2026-11-23T00:00:00+00:00", "role": "judge", "model": "m", "market_id": "a", "cost_usd": 0.1}]
    rows = [row("a", "traded", p=0.9, q=0.5), res("a")]
    md = stats.render_stats(stats.compute_stats(rows, usage))
    heads = [ln for ln in md.splitlines() if ln.startswith("## ")]
    assert heads[-1] == "## Cost per researched market"
    assert heads.index("## Model vs market") == 0


# --- render snapshot ------------------------------------------------------------------------------------------------


def test_render_model_vs_market_snapshot():
    rows = [
        row("a", "traded", ts=T_FIX, p=0.9, q=0.5, q_research=0.5, event_id="e1"),
        row("b", "below_edge", ts=T_FIX, p=0.2, q=0.5, event_id="e2"),
        row("c", "gate_reject", ts=T_OLD, reason="concentrated", q=0.3),
        row("d", "research_skip", ts=T_FIX, reason="no_divergence", p=0.5, q=0.5),
        res("a", 1), res("b", 0), res("c", 0), res("d", 1),
    ]
    md = stats.render_stats(stats.compute_stats(rows))
    sec = md.split("## Model vs market")[1].split("\n## ")[0]
    lines = [ln for ln in sec.splitlines() if ln.startswith(("###", "| "))]
    head = "| group | n markets | n clusters | n with p | Brier(p) | Brier(q) | Brier(p) - Brier(q) [90% cluster CI] |"
    assert lines[0] == "### Current era: judge_fix" and lines[1] == head
    assert lines[2].startswith("| full_research | 2 | 2 | 2 | 0.0250 | 0.2500 | -0.2250 [")
    assert lines[3] == "| quick_skip | 1 | 1 | 1 | 0.2500 | 0.2500 | 0.0000 [0.0000, 0.0000] |"
    assert "### All eras" in lines
    assert any(ln.startswith("| gate_reject:concentrated | 1 | 1 | 0 | n/a | 0.0900 | n/a |") for ln in lines)
    assert "### Brier by pipeline era (full research)" in md and "### Brier by category group (full research)" in md
