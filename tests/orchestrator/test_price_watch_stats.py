"""Price-watch statistics and rendering, on hand-built rows (no network, no files)."""

from __future__ import annotations

from typing import Any

from orchestrator.stats import compute_stats, render_stats
from orchestrator.stats.price_watch import price_watch_stats

SECTION = "## Price watch (early signal, not the final result)"


def pw(market, group="full_research", cp="7d", *, toward=0.05, move=None, gap=0.5, big=False, noisy=False,
       event=None, clv=None, q0=0.40, q_t=None, era="e1", anchor_ts="2026-11-01T00:00:00+00:00") -> dict[str, Any]:
    move = toward if move is None else move
    return {
        "market_id": market, "event_id": event or market, "group": group, "era": era, "anchor_ts": anchor_ts,
        "q0": q0, "q_t": q0 + move if q_t is None else q_t, "p": 0.6, "checkpoint": cp, "move": move,
        "toward": toward, "gap_closed": gap, "big_move": big, "noisy": noisy, "clv": clv,
    }


def _stats(rows, res=None, era=None):
    return price_watch_stats(rows, res or {}, era)


def test_empty_section():
    out = render_stats(compute_stats([], [], [], []))
    assert SECTION in out and "No price-watch rows yet." in out
    assert _stats([])["all"] is None


def test_researched_table():
    rows = [pw("a", toward=0.10), pw("b", toward=-0.04, gap=-0.2), pw("c", toward=0.06), pw("d", cp="3d", toward=0.02)]
    r = _stats(rows)["all"]["researched"]["full_research"]
    v = r["7d"]
    assert v["n"] == 3 and v["clusters"] == 3
    assert abs(v["share_toward"] - 2 / 3) < 1e-9 and v["n_unchanged"] == 0
    assert abs(v["mean"] - 0.04) < 1e-9
    assert abs(v["gap_closed"] - (0.5 - 0.2 + 0.5) / 3) < 1e-9
    assert r["3d"]["n"] == 1 and "1d" not in r


def test_unchanged_excluded_from_share():
    rows = [pw("a", toward=0.1), pw("b", toward=0.0, move=0.0), pw("c", toward=0.0, move=0.0), pw("d", toward=-0.1)]
    v = _stats(rows)["all"]["researched"]["full_research"]["7d"]
    assert v["n"] == 4 and v["n_unchanged"] == 2 and v["share_toward"] == 0.5
    assert _stats([pw("z", toward=0.0, move=0.0)])["all"]["researched"]["full_research"]["7d"]["share_toward"] is None


def test_null_toward_has_no_direction():
    rows = [pw("a", toward=None, move=0.03, gap=None), pw("b", toward=0.1)]
    assert _stats(rows)["all"]["researched"]["full_research"]["7d"]["n"] == 1


def test_noisy_excluded_and_counted():
    rows = [pw("a", toward=0.1), pw("n", toward=0.9, noisy=True), pw("n", cp="3d", toward=0.9, noisy=True)]
    t = _stats(rows)["all"]
    assert t["noisy_markets"] == 1
    assert t["researched"]["full_research"]["7d"]["n"] == 1
    assert "Noisy markets left out: 1." in render_stats(compute_stats([], [], [], rows))


def test_cluster_ci_siblings_widen():
    # siblings share the sign inside an event: 4 up, 4 down -> clusters of same-sign values
    sib = [pw(f"m{i}", toward=(0.1 if i < 4 else -0.1), event=f"e{i // 4}") for i in range(8)]
    indep = [pw(f"m{i}", toward=(0.1 if i < 4 else -0.1)) for i in range(8)]
    ci_i = _stats(indep)["all"]["researched"]["full_research"]["7d"]["ci"]
    st = _stats(sib)["all"]["researched"]["full_research"]["7d"]
    assert st["clusters"] == 2
    assert (st["ci"][1] - st["ci"][0]) > (ci_i[1] - ci_i[0])


def test_filtered_vs_baseline():
    rows = [
        pw("t1", "triage_reject", "14d", big=True), pw("t2", "triage_reject", "14d", big=False),
        pw("t1", "triage_reject", "pre_end", big=True),
        pw("g1", "gate_reject:wide_spread", "14d", big=True),
        pw("f1", "full_research", "14d", big=False), pw("f2", "full_research", "14d", big=False),
        pw("f1", "full_research", "pre_end", big=True),
        pw("x", "full_research", "14d", big=True, noisy=True),
    ]
    rows += [pw("t1", "triage_reject", "3d", big=True), pw("t1", "triage_reject", "7d", big=False),
             pw("f1", "full_research", "3d", big=False)]
    f = _stats(rows)["all"]["filtered"]
    assert f["triage_reject"]["3d"]["mean"] == 1.0 and f["triage_reject"]["7d"]["mean"] == 0.0
    assert f["full_research"]["3d"]["mean"] == 0.0
    assert f["triage_reject"]["14d"]["mean"] == 0.5 and f["triage_reject"]["14d"]["n"] == 2
    assert f["triage_reject"]["pre_end"]["mean"] == 1.0
    assert f["gate_reject:wide_spread"]["14d"]["mean"] == 1.0
    assert f["full_research"]["14d"]["mean"] == 0.0 and f["full_research"]["14d"]["n"] == 2
    assert f["full_research"]["pre_end"]["mean"] == 1.0
    out = render_stats(compute_stats([], [], [], rows))
    assert "full_research (baseline)" in out


def test_traded_clv():
    rows = [pw("a", cp="7d", clv=0.10), pw("b", cp="7d", clv=-0.02), pw("c", cp="7d"), pw("a", cp="1d", clv=0.01)]
    t = _stats(rows)["all"]["traded"]
    assert t["7d"]["n"] == 2 and abs(t["7d"]["mean"] - 0.04) < 1e-9
    assert t["1d"]["n"] == 1 and "3d" not in t


def test_worth_table():
    rows = [
        pw("a", move=0.10, q0=0.40, q_t=0.50), pw("b", move=-0.10, q0=0.60, q_t=0.50),
        pw("c", move=0.10, q0=0.40, q_t=0.50), pw("d", move=0.0, q0=0.5, q_t=0.5),
        pw("u", move=0.1),  # unresolved: ignored
        pw("e", cp="3d", move=0.1),  # wrong checkpoint: ignored
    ]
    res = {"a": 1, "b": 0, "c": 0, "d": 1}
    w = _stats(rows, res)["all"]["worth"]
    assert w["n"] == 4 and w["n_dir"] == 3
    assert abs(w["agree"] - 2 / 3) < 1e-9
    b0 = ((0.4 - 1) ** 2 + 0.6**2 + 0.4**2 + 0.25) / 4
    bt = ((0.5 - 1) ** 2 + 0.5**2 + 0.5**2 + 0.25) / 4
    assert abs(w["brier_q0"] - b0) < 1e-9 and abs(w["brier_qt"] - bt) < 1e-9
    assert abs(w["diff"] - (bt - b0)) < 1e-9 and w["ci"] is not None


def test_worth_empty_without_resolutions():
    w = _stats([pw("a")])["all"]["worth"]
    assert w["n"] == 0
    assert "No resolved researched markets with a 7d row yet." in render_stats(compute_stats([], [], [], [pw("a")]))


def test_current_era_split_and_latest_anchor():
    rows = [pw("a", era="old", toward=0.1), pw("b", era="new", toward=0.2),
            pw("b", era="new", toward=-0.2, anchor_ts="2026-12-01T00:00:00+00:00")]
    s = _stats(rows, era="new")
    assert s["current"]["researched"]["full_research"]["7d"]["n"] == 1
    assert s["current"]["researched"]["full_research"]["7d"]["mean"] == -0.2  # newest anchor wins
    assert s["all"]["researched"]["full_research"]["7d"]["n"] == 2


def test_render_snapshot():
    rows = [pw("a", toward=0.1), pw("b", "triage_reject", "14d", big=True), pw("c", cp="7d", clv=0.03)]
    out = render_stats(compute_stats([], [], [], rows))
    assert SECTION in out
    for frag in ("### Price watch: all eras", "| group | checkpoint | n markets", "share toward",
                 "Filtered: share of markets", "big move by 3d [CI]", "big move by 7d [CI]", "n unchanged", "Traded: mean CLV", "Is the early signal worth anything?"):
        assert frag in out


def test_section_survives_cap_order():
    from orchestrator.phases.p6_overseer import _cap_stats

    out = render_stats(compute_stats([], [], [], [pw("a")]))
    tail = "\n## Cost per researched market\n\n" + "| 0xabc | 1.0 |\n" * 20000
    cut = _cap_stats(out + tail)
    assert SECTION in cut and "Is the early signal worth anything?" in cut
    # real renderer puts the section before the per-market cost table
    assert out.index(SECTION) < out.index("## Cost per researched market") if "## Cost per researched market" in out else True


def test_iter_price_watch_missing_file(tmp_path):
    from orchestrator.llm.usage import iter_price_watch

    assert iter_price_watch(tmp_path) == []
