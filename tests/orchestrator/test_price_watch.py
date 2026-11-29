"""Price watch (stage 2, package A): anchors, checkpoints, rows, idempotence. No network."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from config.trading_constants import PRICE_WATCH
from orchestrator import loop, polymarket_api, price_watch

T0 = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
H = 3600


def _row(stage="research_skip", mid="0xa", ts=T0, **kw):
    base = {"ts": ts.isoformat(), "market_id": mid, "stage": stage, "q": 0.5, "p": 0.7,
            "event_id": "ev1", "category_group": "politics"}
    base.update(kw)
    return base


def _anchor(**kw):
    rows = [_row(**kw)]
    return price_watch.anchors(rows)[0]


def _path(points):
    """points: list of (offset_hours_from_T0, price)."""
    return [(int(T0.timestamp() + h * H), p) for h, p in points]


def test_anchor_latest_per_group_and_reresearch_new_anchor():
    rows = [
        _row("research_skip", ts=T0, reason="no_divergence"),
        _row("research_skip", ts=T0 + timedelta(days=1), reason="no_divergence", q=0.6),
        _row("below_edge", ts=T0 + timedelta(days=2)),
        _row("below_edge", ts=T0 + timedelta(days=1)),  # earlier ts later in file: ts wins
        _row("gate_reject", ts=T0, reason="wide_spread", p=None),
        _row("signal_coverage", mid="_tick"),
    ]
    a = {x["group"]: x for x in price_watch.anchors(rows)}
    assert set(a) == {"quick_skip", "full_research", "gate_reject:wide_spread"}
    assert a["quick_skip"]["q0"] == 0.6
    assert a["full_research"]["ts"] == T0 + timedelta(days=2)
    assert a["gate_reject:wide_spread"]["p"] is None


def test_q_research_preferred_and_filters_have_no_p():
    a = price_watch.anchors([_row("triage_reject", q=0.5, q_research=0.55, p=0.9)])[0]
    assert a["q0"] == 0.55 and a["p"] is None


def test_due_checkpoints_and_pre_end():
    end = T0 + timedelta(days=5)
    a = _anchor(end_date=end.isoformat())
    now = T0 + timedelta(days=100)
    # pre_end = end - 24h = day 4; 7d / 14d lie after it and are not watched
    assert price_watch.due_checkpoints(a, set(), now) == ["1d", "3d", "pre_end"]
    key = (a["market_id"], a["group"], a["anchor_ts"])
    assert price_watch.due_checkpoints(a, {(*key, "1d")}, now) == ["3d", "pre_end"]
    assert price_watch.due_checkpoints(a, {(*key, "pre_end")}, now) == []
    # not yet past
    assert price_watch.due_checkpoints(a, set(), T0 + timedelta(days=2)) == ["1d"]
    # no end_date: day checkpoints only
    b = _anchor()
    assert price_watch.due_checkpoints(b, set(), now) == ["1d", "3d", "7d", "14d"]
    # end before anchor + 24h: no pre_end
    c = _anchor(end_date=(T0 + timedelta(hours=10)).isoformat())
    assert "pre_end" not in price_watch.due_checkpoints(c, set(), now)


def test_point_lookup_6h_limit():
    a = _anchor()
    day1 = 24
    ok = price_watch.checkpoint_row(a, _path([(0, 0.5), (day1 - 5, 0.55)]), "1d")
    assert ok and ok["q_t"] == 0.55
    old = price_watch.checkpoint_row(a, _path([(-46, 0.55)]), "1d")
    assert old and old["q_t"] == 0.55 and old["point_age_hours"] == pytest.approx(70)
    assert ok["point_age_hours"] == pytest.approx(5) and ok["missing"] is False
    assert price_watch.checkpoint_row(a, _path([(-60, 0.5)]), "1d") is None  # older than 72 h
    assert price_watch.checkpoint_row(a, [], "1d") is None
    # point after the checkpoint is not used
    assert price_watch.checkpoint_row(a, _path([(day1 + 1, 0.9)]), "1d") is None


@pytest.mark.parametrize("p,q_t,toward,_closed", [
    (0.7, 0.6, 0.1, None),     # p above q0, price up: toward
    (0.7, 0.4, -0.1, None),  # away
    (0.3, 0.6, -0.1, None),   # p below q0, price up: away
    (0.3, 0.4, 0.1, None),    # p below q0, price down: toward
])
def test_toward_signs(p, q_t, toward, _closed):
    a = _anchor(p=p)
    r = price_watch.checkpoint_row(a, _path([(24, q_t)]), "1d")
    assert r["toward"] == pytest.approx(toward)
    assert r["gap_closed"] == pytest.approx((q_t - 0.5) / (p - 0.5))


def test_gap_closed_clipped_and_dead_zone():
    a = _anchor(p=0.52)  # gap 0.02: boundary has a direction
    r = price_watch.checkpoint_row(a, _path([(24, 0.9)]), "1d")
    assert r["toward"] == pytest.approx(0.4) and r["gap_closed"] == 2.0
    d = _anchor(p=0.51)  # below 0.02: no direction
    r = price_watch.checkpoint_row(d, _path([(24, 0.9)]), "1d")
    assert r["toward"] is None and r["gap_closed"] is None
    n = _anchor(p=None)
    assert price_watch.checkpoint_row(n, _path([(24, 0.9)]), "1d")["toward"] is None


def test_big_move_uses_max_over_window():
    a = _anchor()
    spike = _path([(0, 0.5), (6, 0.7), (12, 0.52), (24, 0.52)])
    r = price_watch.checkpoint_row(a, spike, "1d")
    assert r["move"] == pytest.approx(0.02)
    assert r["max_abs_move"] == pytest.approx(0.2) and r["big_move"] is True
    calm = price_watch.checkpoint_row(a, _path([(0, 0.5), (12, 0.55), (24, 0.52)]), "1d")
    assert calm["big_move"] is False


def test_clv_yes_and_no():
    yes = _anchor(stage="traded", side="YES", price=0.40, p=0.6)
    r = price_watch.checkpoint_row(yes, _path([(24, 0.5)]), "1d")
    assert r["entry"] == 0.40 and r["clv"] == pytest.approx(0.10)
    no = _anchor(stage="traded", side="NO", price=0.45, p=0.3)
    r = price_watch.checkpoint_row(no, _path([(24, 0.4)]), "1d")  # NO now 0.60
    assert r["entry"] == 0.45 and r["clv"] == pytest.approx(0.15)
    other = _anchor(stage="below_edge")
    assert price_watch.checkpoint_row(other, _path([(24, 0.4)]), "1d")["clv"] is None


def test_noisy_label():
    a = _anchor(ts=T0)
    day = 86400
    t0 = int(T0.timestamp())
    jumpy = [(t0 - (7 - i) * day, 0.3 if i % 2 else 0.6) for i in range(7)] + [(t0 + 24 * H, 0.5)]
    r = price_watch.checkpoint_row(a, jumpy, "1d")
    assert r["noisy"] is True and r["daily_std"] > PRICE_WATCH["noisy_daily_std"]
    flat = [(t0 - (7 - i) * day, 0.5 + 0.001 * i) for i in range(7)] + [(t0 + 24 * H, 0.5)]
    assert price_watch.checkpoint_row(a, flat, "1d")["noisy"] is False
    nodata = price_watch.checkpoint_row(a, [(t0 + 24 * H, 0.5)], "1d")
    assert nodata["noisy"] is None and nodata["daily_std"] is None


def _ledger(vault, rows):
    p = vault._dirs["ledger"] / "decisions.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n")


def _fake_api(monkeypatch, calls=None, fail=()):
    monkeypatch.setattr(polymarket_api, "fetch_market", lambda m: {"yes_token_id": f"tok-{m}"})

    def fake(token, start):
        if calls is not None:
            calls.append((token, start))
        if token.endswith(tuple(fail)):
            return None
        return _path([(0, 0.5), (24, 0.55), (72, 0.6), (168, 0.6), (336, 0.6)])

    monkeypatch.setattr(polymarket_api, "fetch_price_path", fake)


def test_run_idempotent(vault, monkeypatch):
    price_watch._YES_TOKEN_CACHE.clear()
    _ledger(vault, [_row()])
    calls = []
    _fake_api(monkeypatch, calls)
    now = T0 + timedelta(days=20)
    s1 = price_watch.run(vault, now)
    assert s1["rows"] == 4 and s1["failures"] == 0 and s1["missing"] == 0
    rows = price_watch.read_watch_rows(vault)
    assert {r["checkpoint"] for r in rows} == {"1d", "3d", "7d", "14d"}
    assert calls[0][1] == int(T0.timestamp() - 7 * 86400)  # start = anchor - 7d
    s2 = price_watch.run(vault, now)
    assert s2["rows"] == 0 and s2["fetched"] == 0
    assert len(price_watch.read_watch_rows(vault)) == 4


def test_fetch_cap_oldest_first(vault, monkeypatch):
    price_watch._YES_TOKEN_CACHE.clear()
    _ledger(vault, [_row(mid=f"0x{i}", ts=T0 + timedelta(days=i)) for i in range(5)])
    calls = []
    _fake_api(monkeypatch, calls)
    monkeypatch.setitem(PRICE_WATCH, "max_fetch_per_tick", 2)
    monkeypatch.setitem(PRICE_WATCH, "workers", 1)
    s = price_watch.run(vault, T0 + timedelta(days=30))
    assert s["fetched"] == 2 and s["due"] == 5
    assert [c[0] for c in calls] == ["tok-0x0", "tok-0x1"]


def test_one_failure_does_not_stop_others(vault, monkeypatch):
    price_watch._YES_TOKEN_CACHE.clear()
    _ledger(vault, [_row(mid="0xbad"), _row(mid="0xgood")])
    _fake_api(monkeypatch, fail=("0xbad",))
    s = price_watch.run(vault, T0 + timedelta(days=20))
    assert s["failures"] == 1 and s["rows"] == 4
    assert {r["market_id"] for r in price_watch.read_watch_rows(vault)} == {"0xgood"}


def test_fetch_exception_counted(vault, monkeypatch):
    price_watch._YES_TOKEN_CACHE.clear()
    _ledger(vault, [_row(mid="0xa"), _row(mid="0xb")])
    monkeypatch.setattr(polymarket_api, "fetch_market", lambda m: {"yes_token_id": m})

    def boom(token, start):
        if token == "0xa":
            raise RuntimeError("x")
        return _path([(24, 0.5)])

    monkeypatch.setattr(polymarket_api, "fetch_price_path", boom)
    s = price_watch.run(vault, T0 + timedelta(days=2))
    assert s["failures"] == 1 and s["rows"] == 1


def test_tick_survives_price_watch_exception(vault, monkeypatch):
    for name in ("phase1_data_ingestion", "phase2_quantitative_routing", "phase3_qualitative_pipeline",
                 "phase4_execution", "phase5_resolution_and_post_mortem", "write_stats"):
        monkeypatch.setattr(loop, name, lambda *a, **k: [])
    monkeypatch.setattr(loop.notify, "emit_digest_if_due", lambda *a, **k: None)
    monkeypatch.setattr(price_watch, "run", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    loop.run_pipeline_tick(vault)  # must not raise


def test_terminal_missing_row_written_once(vault, monkeypatch):
    price_watch._YES_TOKEN_CACHE.clear()
    _ledger(vault, [_row()])
    calls = []
    monkeypatch.setattr(polymarket_api, "fetch_market", lambda m: {"yes_token_id": "t"})
    monkeypatch.setattr(polymarket_api, "fetch_price_path", lambda t, s: calls.append(1) or [])
    # 1d checkpoint only 10 h past: not terminal yet
    s = price_watch.run(vault, T0 + timedelta(hours=34))
    assert s["rows"] == 0 and s["missing"] == 0
    # 60 h past: terminal missing row
    now = T0 + timedelta(hours=24 + 60)
    s = price_watch.run(vault, now)
    rows = price_watch.read_watch_rows(vault)
    assert s["missing"] == 1 and len(rows) == 1
    r = rows[0]
    assert r["missing"] is True and r["q_t"] is None and r["toward"] is None and r["big_move"] is None
    price_watch.run(vault, now)  # 3d (12 h past) is still pending and refetched; 1d is not duplicated
    assert [r["checkpoint"] for r in price_watch.read_watch_rows(vault)] == ["1d"]
    late = T0 + timedelta(days=60)
    price_watch.run(vault, late)
    assert price_watch.run(vault, late)["fetched"] == 0  # everything terminal, never refetched


def test_repeated_fetch_failure_goes_terminal(vault, monkeypatch):
    price_watch._YES_TOKEN_CACHE.clear()
    _ledger(vault, [_row()])
    _fake_api(monkeypatch, fail=("0xa",))
    now = T0 + timedelta(days=20)
    for _ in range(2):
        s = price_watch.run(vault, now)
        assert s["failures"] == 1 and s["rows"] == 0
    s = price_watch.run(vault, now)  # third consecutive failure
    rows = price_watch.read_watch_rows(vault)
    assert s["rows"] == 4 and all(r["missing"] for r in rows)
    assert price_watch.run(vault, now)["fetched"] == 0


def test_success_resets_failure_counter(vault, monkeypatch):
    price_watch._YES_TOKEN_CACHE.clear()
    _ledger(vault, [_row()])
    now = T0 + timedelta(days=20)
    _fake_api(monkeypatch, fail=("0xa",))
    price_watch.run(vault, now); price_watch.run(vault, now)
    monkeypatch.setattr(polymarket_api, "fetch_price_path", lambda t, s: _path([(24, 0.5)]))
    price_watch.run(vault, now)
    assert price_watch._load_failures(vault) == {}
