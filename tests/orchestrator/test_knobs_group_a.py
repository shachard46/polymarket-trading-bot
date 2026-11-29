"""Stage 3 task 3: group A knobs (queue order, gate thresholds, gate fails, triage recheck)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from orchestrator import gate, knobs, ledger, phases, polymarket_api
from orchestrator.phases import common, p3_queue
from orchestrator.phases.common import Phase3Candidate
from tests.orchestrator.test_phase2_gate_triage import Triage, mk


def _cand(mid, end, cm=0.5, group="other", liq=20_000.0, days=None):
    rec = {"end_date": end, "confidence_multiplier": cm, "category_group": group,
           "market_data": {"liquidity": liq, **({} if days is None else {"days_to_resolution": days})}}
    if days is not None:
        rec["days_to_resolution"] = days
    return Phase3Candidate(market_id=mid, kind="initial", filter_record=rec)


def _fixture():
    out = []
    for i in range(10):
        end = None if i == 9 else f"2026-12-{(i * 7) % 5 + 1:02d}T00:00:00Z"
        out.append(_cand(f"m{i}", end, cm=(i % 4) / 4, days=30 - i))
    return out


def test_default_order_unchanged():
    cands = _fixture()
    old = sorted(cands, key=p3_queue._qualitative_rank_key)
    k = knobs.snapshot()
    now = datetime(2026, 11, 29, tzinfo=timezone.utc)
    new = sorted(cands, key=lambda c: p3_queue.queue_sort_key(c, k, now))
    assert [c.market_id for c in new] == [c.market_id for c in old]


def test_category_weight_moves_rank():
    a = _cand("a", "2026-12-01T00:00:00Z", group="sports", days=5)
    b = _cand("b", "2026-12-02T00:00:00Z", group="crypto", days=6)
    assert [c.market_id for c in sorted([a, b], key=lambda c: p3_queue.queue_sort_key(c, knobs.snapshot()))] == ["a", "b"]
    with knobs.override({"category_weight_crypto": 2.0, "category_weight_sports": 0.25}):
        k = knobs.snapshot()
        assert [c.market_id for c in sorted([a, b], key=lambda c: p3_queue.queue_sort_key(c, k))] == ["b", "a"]


def test_priority_score_weights():
    c = _cand("a", "2026-12-01T00:00:00Z", cm=1.0, days=0)
    k = {**knobs.snapshot(), "queue_weight_soon": 0.0, "queue_weight_quiet": 1.0, "queue_weight_size": 0.0}
    assert p3_queue.priority_score(c.filter_record, k) == 1.0


def test_gate_threshold_from_knob():
    row = {"yes_price": 0.4, "no_price": 0.6, "liquidity": 20_000.0, "days_to_resolution": 30,
           "volume": 1000.0, "holder_basis": "supply", "holder_top1": 0.27, "holder_top3": 0.3}
    assert gate.eligibility(row) == (False, "concentrated")
    with knobs.override({"concentrated_top1_supply": 0.30}):
        assert gate.eligibility(row) == (True, "ok")


def test_max_gate_fails_knob():
    rec = {"fail_count": 2, "last_q": 0.4}
    assert "status" not in gate.register_failure(rec, 0.4)
    with knobs.override({"max_gate_fails": 3}):
        assert gate.register_failure(rec, 0.4)["status"] == "retired"


def _two_ticks(vault, days, old_age_days):
    t = Triage()
    m = mk("a")
    phases.phase2_quantitative_routing(vault, [m], runner=t)
    assert len(t.calls) == 1
    rec = vault.read_filter_log("a")
    old = (datetime.now(timezone.utc) - timedelta(days=old_age_days)).isoformat()
    vault.patch_frontmatter("a", "filters", {"triage": {**rec["triage"], "triaged_at": old},
                                             "next_check_at": None})
    with knobs.override({"triage_recheck_days": days}):
        phases.phase2_quantitative_routing(vault, [m], runner=t)
    return t


def test_triage_recheck_off_by_default(vault):
    assert len(_two_ticks(vault, 0, 400).calls) == 1


def test_triage_recheck_after_days(vault):
    assert len(_two_ticks(vault, 30, 40).calls) == 2


def test_triage_recheck_young_cached(vault):
    assert len(_two_ticks(vault, 30, 5).calls) == 1
