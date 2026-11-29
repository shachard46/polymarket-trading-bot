"""Stage 3 task 11: proposals written by the Overseer, numbers computed by code, sent by the concierge."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from obsidian_utils.schemas import EvidencePoint, Hypothesis, Notebook, SliceSpec, TestSpec
from orchestrator import discord_bot as db
from orchestrator import notify, phases
from orchestrator.directives import agent_trials, render_directives
from orchestrator.phases.p6_overseer import process_directive_votes
from tests.orchestrator.test_learning_loop import add_resolutions, doc, fm_of, vault  # noqa: F401  (vault is a fixture)
from tests.orchestrator.test_overseer_two_step import TwoStep

PROP = {
    "what": "Skip markets whose two judges disagree by more than 0.12.",
    "why": "Disagreeing judges lose to the market in crypto.",
    "evidence": "Overseer claims the effect is 9.99 (code numbers below are the truth).",
    "expected_effect": "Fewer bad bets, slightly fewer total bets.",
    "how_we_know": "The same test is re-run weekly on resolved markets.",
}


def _pt(run, effect, n=30, clusters=10, kind="brier_p_minus_q"):
    return EvidencePoint(run_id=run, run_at="2026-11-2%sT00:00:00+00:00" % run[-1], n_markets=n, n_clusters=clusters,
                         effect=effect, ci_low=effect - 0.03, ci_high=effect + 0.02, effect_kind=kind)


def _hyp(i, effect, agent=None):
    kind = "arm_compare" if agent else "model_vs_market"
    return Hypothesis(
        id=f"h{i}", statement=f"Claim number {i} about crypto.", created_run="r1",
        test=TestSpec(kind=kind, slice=SliceSpec(category_group="crypto"), agent=agent),
        history=[_pt("r1", effect), _pt("r2", effect + 0.01)])


def seed_notebook(vault, n=3, agent=None):
    vault.write_notebook(Notebook(hypotheses=[_hyp(i, 0.05 * i, agent) for i in range(1, n + 1)], runs=["r1", "r2"]))


@pytest.fixture(autouse=True)
def _env_and_notebook(vault, monkeypatch):
    monkeypatch.setenv("CONCIERGE_APPROVE_DIRECTIVES", "1")
    monkeypatch.delenv("CONCIERGE_DIRECTIVE_TTL_SEC", raising=False)

    def keep_points(nb, rows, pw_rows, run_id, now):  # code-computed points stay as seeded; only the run is recorded
        out = nb.model_copy(deep=True)
        out.runs.append(run_id)
        return out

    monkeypatch.setattr("orchestrator.notebook.update_all", keep_points)
    seed_notebook(vault)


def run_p6(vault, dec=None):
    add_resolutions(vault, 30, f"x{len(list(notify.outbox_dir(vault).glob('*')))}{datetime.now().timestamp()}")
    vault.patch_directives_frontmatter({"last_overseer_at": "2020-01-01T00:00:00+00:00"})
    run = TwoStep(dec={"proposal": PROP, "hypothesis_ids": ["h1", "h2", "h3"], "rationale": "because"} | (dec or {}))
    phases.phase6_macro_learning_loop(vault, runner=run)
    return run


def vote(vault, pid, v):
    (notify.inbox_dir(vault) / f"vote-{pid}.json").write_text(json.dumps({"proposal_id": pid, "vote": v}))


def proposal_text(vault, n=2):
    return next(notify.outbox_dir(vault).glob(f"directive-v{n}-*.md")).read_text()


def test_approval_default_on(monkeypatch):
    monkeypatch.delenv("CONCIERGE_APPROVE_DIRECTIVES")
    assert notify.approve_directives_enabled() is True
    monkeypatch.setenv("CONCIERGE_APPROVE_DIRECTIVES", "0")
    assert notify.approve_directives_enabled() is False


def test_proposal_file_sections(vault):
    run_p6(vault, {"filters": {"research_max_q_gap": 0.36}})
    text = proposal_text(vault)
    for head in ("## What", "## Why", "## Evidence (Overseer)", "## Numbers from the data (computed by code)",
                 "## Expected effect", "## How we'll know", "## Changes"):
        assert head in text, head
    assert PROP["what"] in text and PROP["expected_effect"] in text
    assert "research_max_q_gap: 0.4 -> 0.36" in text and "range" in text
    assert vault.latest_directives_version() == 1  # parked, not applied


def test_code_numbers_match_notebook(vault):
    run_p6(vault, {"filters": {"research_max_q_gap": 0.36}})
    text = proposal_text(vault)
    nums = text.split("## Numbers from the data (computed by code)")[1].split("\n## ")[0]
    nb = vault.read_notebook()
    for h in nb.hypotheses:
        last = h.history[-1]
        assert h.statement in nums
        assert f"{last.effect:+.3f}" in nums and f"{last.ci_low:+.3f}" in nums and f"{last.ci_high:+.3f}" in nums
        assert f"n={last.n_markets}" in nums and f"events={last.n_clusters}" in nums and "runs=2" in nums
    assert "9.99" not in nums  # never from the Overseer's text
    assert "our accuracy minus market's (lower = we're better)" in nums
    assert "brier_p_minus_q" not in nums


def test_render_under_limit_line_cut(vault):
    long = {k: ("word " * 200)[:590] for k in PROP}
    secs = {"judge": "Prefer reference classes.", "architect": "Ask for the comparator first."}
    run_p6(vault, {"filters": {"research_max_q_gap": 0.36, "research_max_sample_spread": 0.16},
                   "agent_sections": secs, "proposal": long})
    text = proposal_text(vault)
    msg = db.render_directive(text)
    assert len(msg) <= db.MAX_MSG
    assert msg.rstrip().endswith("Tap Yes or No**") and "Ask me about this proposal" in msg
    assert "..." not in msg and all(not ln.endswith("-") for ln in msg.splitlines())
    short = db.render_directive(proposal_text(vault))
    assert "Claim number 1" in short or len(msg) > 1000


def test_vote_after_move_rejected_hyp_watching(vault):
    run_p6(vault, {"filters": {"research_max_q_gap": 0.36}})
    assert {h.status for h in vault.read_notebook().hypotheses} == {"proposed"}
    vault.write_directives({"new_directives_markdown": doc(body="Other."), "rationale": "r"})
    vote(vault, _pid(vault), "yes")
    assert process_directive_votes(vault)["rejected"] == 1
    nb = vault.read_notebook()
    assert {h.status for h in nb.hypotheses} == {"watching"} and all(h.owner_declined_at is None for h in nb.hypotheses)


def test_yes_applies_and_marks_accepted(vault):
    run_p6(vault, {"filters": {"research_max_q_gap": 0.36}})
    vote(vault, _pid(vault), "yes")
    assert process_directive_votes(vault)["applied"] == 1
    assert {h.status for h in vault.read_notebook().hypotheses} == {"accepted"}


def test_decline_marks_and_blocks_direction(vault, caplog):
    down = {"filters": {"research_max_q_gap": 0.36}}
    run_p6(vault, down)
    vote(vault, _pid(vault), "no")
    process_directive_votes(vault)
    nb = vault.read_notebook()
    assert {h.status for h in nb.hypotheses} == {"watching"} and all(h.owner_declined_at for h in nb.hypotheses)
    kd = fm_of(vault)["knob_declined"]["research_max_q_gap"]
    assert kd["direction"] == "down"
    for _ in range(2):  # the next 2 runs: the same direction is blocked
        with caplog.at_level("WARNING"):
            run_p6(vault, down)
        assert not list(notify.outbox_dir(vault).glob("directive-*.md"))
    assert "declined" in caplog.text
    run_p6(vault, {"filters": {"research_max_q_gap": 0.44}})  # the other direction was never blocked
    assert list(notify.outbox_dir(vault).glob("directive-*.md"))
    for p in notify.outbox_dir(vault).glob("directive-*.md"):
        notify.move_to_done(p)
    for p in (notify.outbox_dir(vault) / "_pending").glob("*.json"):
        p.unlink()
    run_p6(vault, down)  # cool-down over
    assert list(notify.outbox_dir(vault).glob("directive-*.md"))


def _trial_setup(vault):
    from tests.orchestrator.test_agent_trials import NEW, OLD, _write

    _write(vault, judge=OLD)
    vault.set_agent_trials({})
    _write(vault, judge=NEW)
    assert "judge" in agent_trials(vault.read_directives())
    seed_notebook(vault, n=1, agent="judge")


def test_trial_decision_waits_for_yes(vault):
    _trial_setup(vault)
    run_p6(vault, {"trial_decisions": [{"agent": "judge", "action": "promote"}], "hypothesis_ids": ["h1"]})
    assert "judge" in agent_trials(vault.read_directives())  # not applied before the vote
    text = (next(notify.outbox_dir(vault).glob("directive-v*.md"))).read_text()
    assert "Trial decisions" in text and "promote" in text and "judge" in text
    pid = next(notify.outbox_dir(vault).glob("directive-v*.md")).stem
    vote(vault, pid, "yes")
    assert process_directive_votes(vault)["applied"] == 1
    assert "judge" not in agent_trials(vault.read_directives())


def test_trial_decision_rechecked_on_yes(vault, caplog):
    _trial_setup(vault)
    run_p6(vault, {"trial_decisions": [{"agent": "judge", "action": "promote"}], "hypothesis_ids": ["h1"]})
    pid = next(notify.outbox_dir(vault).glob("directive-v*.md")).stem
    nb = vault.read_notebook()
    nb.hypotheses[0].history = nb.hypotheses[0].history[:1]  # the floor no longer holds
    vault.write_notebook(nb)
    vote(vault, pid, "yes")
    with caplog.at_level("WARNING"):
        process_directive_votes(vault)
    assert "judge" in agent_trials(vault.read_directives()) and "floor" in caplog.text


def test_trial_decision_applies_at_once_when_approval_off(vault, monkeypatch):
    monkeypatch.setenv("CONCIERGE_APPROVE_DIRECTIVES", "0")
    _trial_setup(vault)
    run_p6(vault, {"trial_decisions": [{"agent": "judge", "action": "promote"}], "hypothesis_ids": ["h1"]})
    assert "judge" not in agent_trials(vault.read_directives())


def test_qa_context_includes_proposal(vault):
    run_p6(vault, {"filters": {"research_max_q_gap": 0.36}})
    ctx = db.build_qa_context(vault, "Why do you propose this? What about the proposal?")
    assert PROP["what"] in ctx and "Claim number 2 about crypto." in ctx
    assert PROP["what"] not in db.build_qa_context(vault, "how is 0xabcdef12 doing?")
    assert PROP["what"] in db.build_qa_context(vault, "tell me about " + _pid(vault))


# ---------------------------------------------------------------- final review fixes (part B)

def _pid(vault):
    files = sorted(notify.outbox_dir(vault).glob("directive-v*.md"))
    assert len(files) == 1, files
    return files[0].stem


def _judge_text(vault):
    from orchestrator.directives import agent_sections
    return agent_sections(vault.read_directives()).get("judge")


def test_approval_drop_and_new_text_same_proposal(vault):
    _trial_setup(vault)
    run_p6(vault, {"trial_decisions": [{"agent": "judge", "action": "drop"}], "hypothesis_ids": ["h1"],
                   "agent_sections": {"judge": "Brand new judge text."}})
    pid = _pid(vault)
    vote(vault, pid, "yes")
    assert process_directive_votes(vault)["applied"] == 1
    assert _judge_text(vault) == "Brand new judge text."
    assert agent_trials(vault.read_directives())["judge"]["previous"] == "Prefer reference classes."


def test_approval_new_text_while_in_trial_not_sent(vault, caplog):
    _trial_setup(vault)
    with caplog.at_level("WARNING"):
        run_p6(vault, {"hypothesis_ids": ["h1"], "agent_sections": {"judge": "Yet another text."}})
    assert not list(notify.outbox_dir(vault).glob("directive-*.md"))
    assert "trial" in caplog.text and "judge" in caplog.text


def test_render_keeps_every_change_line(vault):
    long = {k: ("word " * 200)[:590] for k in PROP}
    secs = {"judge": "Prefer reference classes.", "architect": "Ask for the comparator first."}
    run_p6(vault, {"filters": {"research_max_q_gap": 0.36, "research_max_sample_spread": 0.16},
                   "agent_sections": secs, "proposal": long})
    text = proposal_text_any(vault)
    # inflate the Changes block so the whole message cannot fit
    text = text.replace("## Changes\n\n", "## Changes\n\n- Section for zeta: new (" + "x" * 300 + ")\n")
    msg = db.render_directive(text)
    assert len(msg) <= db.MAX_MSG
    for needle in ("research_max_q_gap: 0.4 -> 0.36", "research_max_sample_spread", "Section for judge",
                   "Section for architect"):
        assert needle in msg, needle
    assert "Full proposal" in msg and "directive-v" in msg
    assert msg.rstrip().endswith("Tap Yes or No**")
    # numbers lines are whole: every kept hypothesis line still carries its n= and events=
    for ln in msg.splitlines():
        if ln.startswith("- h") or "Claim number" in ln:
            assert "n=" in ln and "events=" in ln and "runs=" in ln, ln


def proposal_text_any(vault):
    return (next(notify.outbox_dir(vault).glob("directive-v*.md"))).read_text()


def test_proposal_ids_unique_and_second_supersedes_first(vault, caplog):
    _trial_setup(vault)
    dec = {"trial_decisions": [{"agent": "judge", "action": "promote"}], "hypothesis_ids": ["h1"]}
    run_p6(vault, dec)
    first = _pid(vault)
    with caplog.at_level("INFO"):
        run_p6(vault, dec)
    second = _pid(vault)
    assert first != second and first.startswith("directive-v") and second.startswith("directive-v")
    assert len(list((notify.outbox_dir(vault) / "_pending").glob("directive-v*.json"))) == 1
    assert "supersed" in caplog.text
    vote(vault, first, "yes")  # message A is gone: nothing applies
    assert process_directive_votes(vault)["applied"] == 0
    assert "judge" in agent_trials(vault.read_directives())
    vote(vault, second, "yes")
    assert process_directive_votes(vault)["applied"] == 1
    assert "judge" not in agent_trials(vault.read_directives())


def test_old_style_proposal_id_still_votable(vault):
    run_p6(vault, {"filters": {"research_max_q_gap": 0.36}})
    pid = _pid(vault)
    out = notify.outbox_dir(vault)
    (out / "_pending" / f"{pid}.json").rename(out / "_pending" / "directive-v2.json")
    (out / f"{pid}.md").rename(out / "directive-v2.md")
    vote(vault, _pid(vault), "yes")
    assert process_directive_votes(vault)["applied"] == 1


def test_floor_drop_with_trial_decision_rewrites_what_why(vault, monkeypatch):
    _trial_setup(vault)
    run_p6(vault, {"filters": {"research_max_q_gap": 0.36}, "hypothesis_ids": ["h1"],
                   "trial_decisions": [{"agent": "judge", "action": "drop"}]})
    monkeypatch.setattr("orchestrator.phases.p6_overseer._floor_met", lambda nb, ids: False)
    for p in notify.outbox_dir(vault).glob("directive-*.md"):
        notify.move_to_done(p)
    for p in (notify.outbox_dir(vault) / "_pending").glob("*.json"):
        p.unlink()
    run_p6(vault, {"filters": {"research_max_q_gap": 0.36}, "hypothesis_ids": ["h1"],
                   "trial_decisions": [{"agent": "judge", "action": "drop"}]})
    text = proposal_text_any(vault)
    assert PROP["what"] not in text
    assert "Drop the new judge guidance" in text
    assert "did not pass the safety floor" in text


@pytest.mark.parametrize("dec", [
    {"trial_decisions": [{"agent": "nosuch", "action": "drop"}]},
    {"trial_decisions": [{"agent": "judge", "action": "explode"}]},
    {"agent_sections": ["not", "a", "dict"]},
])
@pytest.mark.parametrize("approval", ["1", "0"])
def test_malformed_structure_rejects_whole_output(vault, monkeypatch, caplog, dec, approval):
    monkeypatch.setenv("CONCIERGE_APPROVE_DIRECTIVES", approval)
    with caplog.at_level("ERROR"):
        run_p6(vault, dec | {"filters": {"research_max_q_gap": 0.36}, "hypothesis_ids": ["h1"]})
    assert vault.latest_directives_version() == 1
    assert not list(notify.outbox_dir(vault).glob("directive-*.md"))
    assert "rejected" in caplog.text.lower()
    assert fm_of(vault)["last_overseer_at"].startswith("2020-01-01")


def test_malformed_output_writes_nothing_twice(vault):
    before = vault.read_notebook().model_dump_json()
    bad = {"trial_decisions": [{"agent": "nosuch", "action": "drop"}], "hypothesis_ids": ["h1"]}
    run_p6(vault, bad)
    run_p6(vault, bad)
    assert vault.read_notebook().model_dump_json() == before  # no run id, no new evidence points
    assert fm_of(vault)["last_overseer_at"].startswith("2020-01-01")


@pytest.mark.parametrize("approval", ["1", "0"])
def test_rejected_directive_write_counts_the_run(vault, monkeypatch, approval):
    monkeypatch.setenv("CONCIERGE_APPROVE_DIRECTIVES", approval)
    run_p6(vault, {"filters": {"research_max_q_gap": 5.0}, "hypothesis_ids": ["h1"]})  # far out of bounds
    assert vault.latest_directives_version() == 1
    assert not fm_of(vault)["last_overseer_at"].startswith("2020-01-01")  # the run happened: no repeat next tick
    assert len(vault.read_notebook().runs) == 3  # r1, r2 + this run, once


def test_proposal_text_may_mention_market_price():
    """Proposal text goes only to the owner; it may compare our accuracy with the market price."""
    from orchestrator.phases import p6_overseer
    out = p6_overseer._clean_proposal({"what": "Lower research_max_q_gap", "why": "Our Brier beat the market price "
                                       "less often when the odds were extreme."}, "rationale")
    assert out is not None and "market price" in out["why"]
    assert p6_overseer._clean_proposal({"why": "see https://x.com"}, "r") is None
