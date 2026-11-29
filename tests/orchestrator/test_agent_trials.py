"""Stage 3 task 10: A/B trials for agent directive sections."""

from __future__ import annotations

import pytest

from obsidian_utils.schemas import Hypothesis, Notebook, EvidencePoint, SliceSpec, TestSpec, VaultWriteError
from orchestrator import ledger, phases
from orchestrator.directives import (
    DirectiveBoundsError,
    agent_directive_for,
    agent_trials,
    apply_trial_decisions,
    render_directives,
    trial_arms,
)
from orchestrator.stats.render import compute_stats, render_stats
from tests.orchestrator.test_research_redesign import World, _seed  # noqa: F401 - World used via fixture below

OLD = "Prefer reference classes."
NEW = "Prefer reference classes and recent polls."
IDS = [f"0x{i:04x}" for i in range(400)]


@pytest.fixture()
def world(monkeypatch, vault):
    return World(monkeypatch, vault)


def _write(vault, **sections):
    text = render_directives(vault.read_directives(), filters={}, agent_sections=sections)
    return vault.write_directives({"new_directives_markdown": text, "rationale": "t"})


def _start_trial(vault, agent="judge", old=None, new=NEW):
    if old is not None:
        _write(vault, **{agent: old})
        vault.set_agent_trials({})  # the old text is established (no running trial)
    _write(vault, **{agent: new})
    return vault.read_directives()


def test_trial_splits_half(vault):
    text = _start_trial(vault, old=OLD)
    tr = agent_trials(text)["judge"]
    assert tr["previous"] == OLD and tr["since_version"] == vault.latest_directives_version()
    arms = [trial_arms(i, text)["judge"] for i in IDS]
    share = arms.count("new") / len(IDS)
    assert 0.42 <= share <= 0.58
    assert set(arms) == {"new", "old"}
    texts = {a: agent_directive_for("judge", i, text) for i, a in zip(IDS, arms)}
    assert all(t in ((NEW, "new"), (OLD, "old")) for t in texts.values())


def test_no_trial_without_change_and_old_file(vault):
    assert agent_trials(vault.read_directives()) == {}
    assert trial_arms("m1", vault.read_directives()) == {}
    _write(vault, judge=NEW)  # first text starts a trial against "no section"
    text = vault.read_directives()
    assert agent_trials(text)["judge"]["previous"] == ""
    arms = {trial_arms(i, text)["judge"] for i in IDS[:40]}
    assert arms == {"new", "old"}
    old_id = next(i for i in IDS if trial_arms(i, text)["judge"] == "old")
    assert agent_directive_for("judge", old_id, text) == (None, "old")


def test_rerun_new_version_new_arm(vault):
    t1 = _start_trial(vault, old=OLD)
    a1 = {i: trial_arms(i, t1)["judge"] for i in IDS}
    vault.set_agent_trials({})  # promote-like: end the trial, then a new text starts another
    _write(vault, judge="Prefer reference classes, recent polls and base rates.")
    t2 = vault.read_directives()
    assert agent_trials(t2)["judge"]["since_version"] > agent_trials(t1)["judge"]["since_version"]
    a2 = {i: trial_arms(i, t2)["judge"] for i in IDS}
    assert any(a1[i] != a2[i] for i in IDS)


def test_second_text_during_trial_rejected(vault):
    _start_trial(vault, old=OLD)
    with pytest.raises((VaultWriteError, DirectiveBoundsError)):
        _write(vault, judge="Something else entirely, but similar enough. " + NEW)
    # another agent may still start its own trial; the judge trial is untouched
    _write(vault, architect="Ask a comparator question.")
    assert set(agent_trials(vault.read_directives())) == {"judge", "architect"}
    # an unchanged judge section during a trial is fine (another agent's section may change)
    _write(vault, post_mortem="Name the missing fact.")
    assert agent_trials(vault.read_directives())["judge"]["previous"] == OLD


def test_post_mortem_no_trial(vault):
    _write(vault, post_mortem="Name the missing fact.")
    text = vault.read_directives()
    assert agent_trials(text) == {}
    assert agent_directive_for("post_mortem", "m1", text) == ("Name the missing fact.", None)
    _write(vault, post_mortem="Name the missing fact and the date.")  # change applies at once, no rejection
    assert agent_trials(vault.read_directives()) == {}


def _nb_with(agent, runs=2, clusters=9):
    pts = [EvidencePoint(run_id=f"r{i}", run_at="t", n_markets=clusters, n_clusters=clusters, effect=-0.01)
           for i in range(runs)]
    h = Hypothesis(id="h1", statement="x", test=TestSpec(kind="arm_compare", agent=agent), created_run="r0", history=pts)
    return Notebook(hypotheses=[h], runs=["r0"])


def test_trial_auto_hypothesis(vault):
    _start_trial(vault, old=OLD)
    nb = vault.read_notebook()
    hs = [h for h in nb.hypotheses if h.test.kind == "arm_compare" and h.test.agent == "judge" and h.status != "dropped"]
    assert len(hs) == 1 and hs[0].test.slice.scoring_group == "full_research"
    assert hs[0].history == []


def test_promote_and_drop(vault):
    _start_trial(vault, old=OLD)
    # floor not met -> rejected, trial kept
    applied, rejected = apply_trial_decisions(vault, [{"agent": "judge", "action": "promote"}])
    assert not applied and rejected and "judge" in agent_trials(vault.read_directives())
    # floor met -> promote keeps the new text, ends the trial, no version bump
    vault.write_notebook(_nb_with("judge"))
    v = vault.latest_directives_version()
    applied, rejected = apply_trial_decisions(vault, [{"agent": "judge", "action": "promote"}])
    assert applied == [{"agent": "judge", "action": "promote"}] and not rejected
    text = vault.read_directives()
    assert agent_trials(text) == {} and agent_directive_for("judge", "m1", text) == (NEW, None)
    assert vault.latest_directives_version() == v
    # second trial, then drop: previous text restored, trial gone, new version
    _write(vault, judge="Prefer reference classes only.")
    vault.write_notebook(_nb_with("judge"))
    applied, rejected = apply_trial_decisions(vault, [{"agent": "judge", "action": "drop"}], hypothesis_ids=["h1"])
    assert applied and not rejected
    text = vault.read_directives()
    assert agent_trials(text) == {} and agent_directive_for("judge", "m1", text) == (NEW, None)
    # unknown agent / no trial / cited hypothesis for another agent
    _, rejected = apply_trial_decisions(vault, [{"agent": "judge", "action": "promote"}])
    assert rejected
    _write(vault, architect="Ask a comparator question.")
    vault.write_notebook(_nb_with("judge"))
    _, rejected = apply_trial_decisions(vault, [{"agent": "architect", "action": "drop"}])
    assert rejected and "architect" in agent_trials(vault.read_directives())


def test_restore_uses_restored_versions_own_trials(vault):
    _write(vault, judge=OLD)
    vault.set_agent_trials({})
    v_plain = vault.latest_directives_version()
    _write(vault, judge=NEW)
    v_trial = vault.latest_directives_version()
    assert agent_trials(vault.read_directives())["judge"]["since_version"] == v_trial
    vault.restore_directives(v_plain, "revert")
    text = vault.read_directives()
    assert agent_trials(text) == {} and agent_directive_for("judge", "m1", text) == (OLD, None)
    vault.restore_directives(v_trial, "forward")
    text = vault.read_directives()
    assert agent_trials(text)["judge"] == {"since_version": v_trial, "previous": OLD}
    assert agent_directive_for("judge", "m1", text)[0] in (NEW, OLD)


def _seed_markets(world, vault, n=12):
    text = vault.read_directives()
    arms = {}
    for i in range(n):
        mid = f"m{i}"
        world.market(mid, 0.42, event_id=f"e{i}")
        _seed(vault, mid)
        arms[mid] = trial_arms(mid, text)["judge"]
    return arms


def test_arm_recorded_per_row(world, vault):
    _start_trial(vault, old=OLD)
    arms = _seed_markets(world, vault)
    world.dr_p = 0.6
    assert phases.phase3_qualitative_pipeline(vault, runner=world.runner)
    seen = 0
    for mid, arm in arms.items():
        fm = vault.read_market_record(mid, "active")
        if fm:  # researched: the report carries the arm (phase 4 copies it onto the trade / below_edge row)
            assert fm["agent_arms"] == {"judge": arm}
            seen += 1
    assert seen


def test_arm_recorded_on_skip_rows(world, vault):
    _start_trial(vault, old=OLD)
    arms = _seed_markets(world, vault)
    world.dr_p = 0.99  # far from q=0.42: probable_misread skip rows
    phases.phase3_qualitative_pipeline(vault, runner=world.runner)
    skips = [r for r in ledger.iter_rows(vault) if r["stage"] == "research_skip" and r.get("pipeline")]
    assert skips
    for r in skips:
        assert r["agent_arms"] == {"judge": arms[r["market_id"]]}


def test_no_arms_field_outside_trial(world, vault):
    world.market("m1", 0.42)
    _seed(vault, "m1")
    world.dr_p = 0.6
    phases.phase3_qualitative_pipeline(vault, runner=world.runner)
    assert all("agent_arms" not in r for r in ledger.iter_rows(vault))


def _row(m, p, q, y, arm, ev=None, ts="2026-12-01T00:00:00+00:00"):
    return [
        {"market_id": m, "stage": "below_edge", "ts": ts, "p": p, "q": q, "event_id": ev or m,
         "agent_arms": {"judge": arm}},
        {"market_id": m, "stage": "resolution", "outcome_yes": y, "ts": "2026-12-30T00:00:00+00:00"},
    ]


def test_trial_stats_section():
    rows = []
    pw = []
    for i in range(6):
        rows += _row(f"n{i}", 0.9, 0.5, 1, "new")
        rows += _row(f"o{i}", 0.6, 0.5, 1, "old")
        for m, toward in ((f"n{i}", 0.06), (f"o{i}", 0.02)):
            pw.append({"market_id": m, "event_id": m, "group": "full_research", "era": "scout_quick",
                       "anchor_ts": "2026-12-01T00:00:00+00:00", "checkpoint": "7d", "toward": toward,
                       "big_move": False, "noisy": False, "q0": 0.5, "q_t": 0.5 + toward})
    s = compute_stats(rows, [], [], pw)
    t = s["agent_trials"]["judge"]
    assert t["new"]["n"] == 6 and t["old"]["n"] == 6
    assert t["new"]["brier_diff"] == pytest.approx(0.01 - 0.25)
    assert t["old"]["brier_diff"] == pytest.approx(0.16 - 0.25)
    assert t["new"]["toward"]["mean"] == pytest.approx(0.06)
    assert t["old"]["toward"]["mean"] == pytest.approx(0.02)
    md = render_stats(s)
    assert "## Agent directive trials" in md and "judge" in md
    empty = render_stats(compute_stats([], [], [], []))
    assert "## Agent directive trials" in empty


def test_quick_rows_carry_web_trial_arm_only(world, vault):
    _write(vault, web_search=OLD)
    vault.set_agent_trials({})
    _write(vault, web_search=NEW, judge=NEW)  # both start trials; judge is null in quick
    text = vault.read_directives()
    for i in range(10):
        world.market(f"m{i}", 0.42, event_id=f"e{i}")
        _seed(vault, f"m{i}")
    world.dr_p = (0.42, 0.40, 0.44)  # q inside a narrow range: quick no_divergence skip
    phases.phase3_qualitative_pipeline(vault, runner=world.runner)
    skips = [r for r in ledger.iter_rows(vault) if r["stage"] == "research_skip" and r.get("reason") == "no_divergence"]
    assert skips
    for r in skips:
        assert r["agent_arms"] == {"web_search": trial_arms(r["market_id"], text)["web_search"]}


def test_auto_revert_with_running_trial(vault):
    from orchestrator.phases import p6_overseer

    _write(vault, judge=OLD)
    vault.set_agent_trials({})
    v_plain = vault.latest_directives_version()
    _write(vault, judge=NEW)  # trial running on the version being reverted
    assert "judge" in agent_trials(vault.read_directives())
    new_v = vault.restore_directives(v_plain, "auto-revert: Brier worse")
    text = vault.read_directives()
    assert new_v == vault.latest_directives_version() and agent_trials(text) == {}
    assert agent_directive_for("judge", "m1", text) == (OLD, None)
