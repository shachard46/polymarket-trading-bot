"""compute_stats, stats.md rendering (one renderer per section) and write_stats."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from config import trading_constants
from obsidian_utils import ObsidianManager
from orchestrator import ledger
from orchestrator.stats.calc import bootstrap_diff_ci, brier, calibration_table, log_loss
from orchestrator.stats.groups import (
    _COUNTERFACTUAL_STAGES,
    brier_by_category_group,
    current_era,
    brier_by_era,
    model_vs_market,
    scored_items,
    brier_by_evidence_source,
    brier_by_judge_arm,
    brier_by_judge_model_arm,
    researched_by_judge_model_arm,
    brier_by_prior_kind,
    researched_by_prior_kind,
    brier_by_model,
    confidence_signal_stats,
    brier_by_provider,
    brier_by_runner_backend,
    brier_shadow,
    false_negative_rate,
    fit_lambda,
    gate_flag_stats,
    market_integrity_stats,
    resolutions,
    scored_triples,
    signal_coverage_stats,
    triage_shadow_stats,
)
from orchestrator.stats.cost import cost_stats, web_filter_stats
from orchestrator.stats.price_watch import CHECKPOINTS, price_watch_stats
from orchestrator.stats.trials import agent_trial_stats
from orchestrator.stats.pnl import TAX, _group, _pnl_groups, offers_stats, pnl_summary


def compute_stats(
    rows: list[dict[str, Any]], usage: list[dict[str, Any]] | None = None,
    web_filter: list[dict[str, Any]] | None = None, price_watch: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Every statistic over ``rows`` (ledger rows, scanned once by the caller) and LLM ``usage`` rows."""
    res = resolutions(rows)
    items = scored_items(rows)
    triples = [t[:3] for t in items]
    out: dict[str, Any] = {"n_resolved": len(res), "n_scored": len(triples)}
    if triples:
        ps = [t[0] for t in triples]
        qs = [t[1] for t in triples]
        ys = [t[2] for t in triples]
        out.update(
            brier_p=brier(ps, ys),
            brier_q=brier(qs, ys),
            logloss_p=log_loss(ps, ys),
            logloss_q=log_loss(qs, ys),
            brier_diff=brier(ps, ys) - brier(qs, ys),
            brier_diff_ci=bootstrap_diff_ci(triples, [t[3] for t in items]),
        )
    out["model_vs_market"] = model_vs_market(rows)
    out["brier_by_era"] = brier_by_era(rows)
    out["brier_by_category_group"] = brier_by_category_group(rows)
    out["brier_shadow"] = brier_shadow(rows)
    out["triage_shadow"] = triage_shadow_stats(rows)
    out["signal_coverage"] = signal_coverage_stats(rows)
    out["gate_flags"] = gate_flag_stats(rows)
    out["market_integrity"] = market_integrity_stats(rows)
    out["calibration"] = calibration_table(triples)
    out["brier_by_evidence_source"] = brier_by_evidence_source(rows)
    out["brier_by_judge_arm"] = brier_by_judge_arm(rows)
    out["brier_by_judge_model_arm"] = brier_by_judge_model_arm(rows)
    out["researched_by_judge_model_arm"] = researched_by_judge_model_arm(rows)
    out["brier_by_prior_kind"] = brier_by_prior_kind(rows)
    out["researched_by_prior_kind"] = researched_by_prior_kind(rows)
    out["confidence_signals"] = confidence_signal_stats(rows)
    out["brier_by_runner_backend"] = brier_by_runner_backend(rows)
    out["brier_by_model"] = brier_by_model(rows)
    out["brier_by_provider"] = brier_by_provider(rows)
    out["offers"] = offers_stats(rows)
    traded = _pnl_groups(rows, res, ("traded",))
    summ = pnl_summary(rows, ("traded",))
    out["pnl_total"] = summ["pre_tax"]
    out["pnl_tax"] = summ["tax"]
    out["pnl_after_tax"] = summ["after_tax"]
    out["pnl_tax_by_year"] = summ["tax_by_year"]
    out["pnl_n"] = len(traded)
    out["pnl_by_category"] = _group(traded, "category")
    out["pnl_by_reason"] = _group(traded, "reason")
    cf = _pnl_groups(rows, res, _COUNTERFACTUAL_STAGES, default_size=1.0)
    out["counterfactual_by_stage"] = _group(cf, "stage")
    out["counterfactual_after_tax"] = pnl_summary(rows, _COUNTERFACTUAL_STAGES, default_size=1.0)
    out["false_negative"] = false_negative_rate(rows)
    out["lambda"] = fit_lambda(rows)
    out["cost"] = cost_stats(rows, usage or [])
    out["web_filter"] = web_filter_stats(web_filter or [])
    out["agent_trials"] = agent_trial_stats(rows, price_watch or [])
    out["price_watch"] = price_watch_stats(price_watch or [], res, current_era(rows))
    return out


def _fmt(x: Any, nd: int = 4) -> str:
    return "n/a" if x is None else f"{x:.{nd}f}"


def _tax_desc() -> str:
    return f"annual_offset: {int(TAX * 100)}% of net gains per calendar year, losses offset within the year"


def _mvm_table(stats_by_group: dict[str, Any]) -> list[str]:
    L = ["| group | n markets | n clusters | n with p | Brier(p) | Brier(q) | Brier(p) - Brier(q) [90% cluster CI] |",
         "|---|---|---|---|---|---|---|"]
    for g, v in stats_by_group.items():
        if v["ci"] is None:
            diff = "n/a"
        else:
            diff = f"{_fmt(v['diff'])} [{_fmt(v['ci'][0])}, {_fmt(v['ci'][1])}]"
        bq = v["brier_q"] if v["brier_q_p"] is None else v["brier_q_p"]
        L.append(f"| {g} | {v['n']} | {v['clusters']} | {v['n_p']} | {_fmt(v['brier_p'])} | {_fmt(bq)} | {diff} |")
    return L


def _render_model_vs_market(s: dict[str, Any]) -> list[str]:
    mvm = s.get("model_vs_market") or {"current_era": None, "current": {}, "all": {}}
    L = [
        "# Stats",
        "",
        f"_Generated {datetime.now(tz=timezone.utc).isoformat()}_",
        "",
        f"Resolved markets: **{s['n_resolved']}** (full-research markets scored with p and q: {s['n_scored']})",
        "",
        "## Model vs market",
        "",
        "Groups mean different things: `full_research` is the researched estimate (the only group that tests the "
        "research); `quick_skip` is the memory/scout quick estimate; `triage_reject` and `gate_reject:<reason>` are "
        "markets a filter dropped (only Brier(q) is available, so these rows test the filter, not the research); "
        "`shadow` is measure-only. One market counts once per group (its latest row by time, before resolution); "
        "for full research Brier(q) uses the price at research time. Brier(q) is taken on the same markets as Brier(p) "
        "where a group has p. CIs resample whole events (siblings are not independent). Negative = model better.",
        "",
    ]
    cur = mvm["current_era"]
    L += [f"### Current era: {cur}" if cur else "### Current era: none yet", ""]
    L += _mvm_table(mvm["current"]) if mvm["current"] else ["No resolved markets in the current era yet."]
    L += ["", "### All eras", ""]
    L += _mvm_table(mvm["all"]) if mvm["all"] else ["No resolved markets yet."]
    if "brier_p" in s:
        L += ["", f"Full research, all eras: Brier(p) {_fmt(s['brier_p'])} vs Brier(q) {_fmt(s['brier_q'])}; "
              f"log-loss p {_fmt(s['logloss_p'])} vs q {_fmt(s['logloss_q'])}."]
    return L


def _render_brier_by(s: dict[str, Any], title: str, field: str, key: str) -> list[str]:
    L = ["", f"### Brier by {title}", "", f"| {field} | n | Brier(p) | Brier(p) - Brier(q) |", "|---|---|---|---|"]
    L += [f"| {k} | {n} | {_fmt(bp)} | {_fmt(d)} |" for k, (n, bp, d) in s.get(key, {}).items()]
    return L


def _render_judge_arms(s: dict[str, Any]) -> list[str]:
    """1 judge vs 2 judges: Brier from the ledger, judge cost per researched market from tagged usage rows."""
    brier = s.get("brier_by_judge_arm", {})
    cost = (s.get("cost") or {}).get("judge_arm_cost", {})
    L = ["", "### Judge arms (1 vs 2 judges)", "",
         "| judge_arm | n scored | Brier(p) | Brier(p) - Brier(q) | n researched | judge cost USD | judge cost per researched market USD |",
         "|---|---|---|---|---|---|---|"]
    for arm in sorted(set(brier) | set(cost)):
        n, bp, d = brier.get(arm, (0, None, None))
        nm, total, per = cost.get(arm, (0, None, None))
        L.append(f"| {arm} | {n} | {_fmt(bp)} | {_fmt(d)} | {nm} | {_fmt(total)} | {_fmt(per)} |")
    return L


def _render_judge_model_arms(s: dict[str, Any]) -> list[str]:
    """Judge MODEL A/B (deepseek / sonnet vs the models.yaml judge): researched / scored counts, Brier, fallbacks, cost per FULL market."""
    brier = s.get("brier_by_judge_model_arm", {})
    researched = s.get("researched_by_judge_model_arm", {})
    cost = (s.get("cost") or {}).get("judge_model_arm_cost", {})
    web = (s.get("cost") or {}).get("judge_model_arm_web_cost", {})
    L = ["", "### Brier by judge model arm", "",
         "| judge_model_arm | n researched | n fell back to primary | n resolved | Brier(p) | Brier(p) - Brier(q) | "
         "mean judge cost per FULL market USD | mean web cost per market USD |", "|---|---|---|---|---|---|---|---|"]
    for arm in sorted(set(brier) | set(researched) | set(cost) | set(web)):
        n, bp, d = brier.get(arm, (0, None, None))
        nr, nf = researched.get(arm, (0, 0))
        per = cost.get(arm, (0, None, None))[2]
        L.append(f"| {arm} | {nr} | {nf} | {n} | {_fmt(bp)} | {_fmt(d)} | {_fmt(per)} | {_fmt(web.get(arm, (0, None, None))[2])} |")
    return L


def _render_prior_kinds(s: dict[str, Any]) -> list[str]:
    """Judge prior (reference_class | structural | judgment): how many researched, how many scored, Brier vs market."""
    brier = s.get("brier_by_prior_kind", {})
    researched = s.get("researched_by_prior_kind", {})
    L = ["", "### Prior kinds", "",
         "| prior_kind | n researched | n scored | Brier(p) | Brier(p) - Brier(q) |", "|---|---|---|---|---|"]
    for kind in sorted(set(brier) | set(researched)):
        n, bp, d = brier.get(kind, (0, None, None))
        L.append(f"| {kind} | {researched.get(kind, 0)} | {n} | {_fmt(bp)} | {_fmt(d)} |")
    return L


def _render_confidence_signals(s: dict[str, Any]) -> list[str]:
    """Three confidence signals side by side (all researched markets): which one sorts good from bad estimates."""
    L = ["", "### Confidence signals", "",
         "Code level drives sizing (SIZING_CONFIDENCE_SIGNAL); judge score and range width are recorded for comparison. "
         "Lambda is fitted per bucket (n<50 shows the placeholder).", "",
         "| signal | bucket | n researched | n resolved | Brier(p) | mean abs(p - outcome) | fitted lambda |",
         "|---|---|---|---|---|---|---|"]
    for e in s.get("confidence_signals", []):
        lam = "n<50" if e["lam"] is None else _fmt(e["lam"], 2)
        L.append(
            f"| {e['signal']} | {e['bucket']} | {e['researched']} | {e['resolved']} | {_fmt(e['brier'])} | "
            f"{_fmt(e['mean_abs'])} | {lam} |"
        )
    return L


def _render_shadow(s: dict[str, Any]) -> list[str]:
    n_sh, b_quick, b_full, b_mkt = s.get("brier_shadow", (0, None, None, None))
    return [
        "", "### Shadow: quick vs full vs market", "",
        f"Resolved shadow markets (quick no_divergence skips run through FULL anyway): {n_sh}.",
        "", "| quick p | full p | market q |", "|---|---|---|",
        f"| {_fmt(b_quick)} | {_fmt(b_full)} | {_fmt(b_mkt)} |",
    ]


def _render_signal_coverage(s: dict[str, Any]) -> list[str]:
    L = ["", "### Signal coverage (missing / total of gated markets)", "",
         "| signal | latest tick | % | last 7 days | % |", "|---|---|---|---|---|"]
    alert = trading_constants.SIGNAL_COVERAGE_ALERT_FRAC
    for sig, d in s.get("signal_coverage", {}).get("signals", {}).items():
        cells = []
        for m, t in (d["latest"], d["week"]):
            frac = m / t if t else None
            flag = " ⚠" if frac is not None and frac > alert else ""
            cells += [f"{m}/{t}", f"{_fmt(None if frac is None else 100 * frac, 1)}%{flag}"]
        L.append(f"| {sig} | " + " | ".join(cells) + " |")
    return L


def _render_triage_shadow(s: dict[str, Any]) -> list[str]:
    L = ["", "### Triage shadow: quick p vs market (resolved triage rejects)", "",
         "| reason | n | Brier(quick p) | Brier(q) |", "|---|---|---|---|"]
    for kind, (n, bp, bq) in s.get("triage_shadow", {}).items():
        L.append(f"| {kind} | {n} | {_fmt(bp)} | {_fmt(bq)} |")
    return L


def _render_gate_flags(s: dict[str, Any]) -> list[str]:
    L = ["", "### Gate flags vs market calibration", "",
         "Brier(q) on resolved markets, by gate flag vs markets that passed the gate.", "",
         "| group | n | Brier(q) |", "|---|---|---|"]
    for key, (n, bq) in s.get("gate_flags", {}).items():
        L.append(f"| {key} | {n} | {_fmt(bq)} |")
    return L


def _render_integrity(s: dict[str, Any]) -> list[str]:
    mi = s.get("market_integrity") or {"bands": {}, "rejects": {}}
    L = ["", "### Market integrity", "",
         "Brier(q) on resolved markets by integrity score band, and by integrity gate-reject reason.", "",
         "| group | n | Brier(q) |", "|---|---|---|"]
    for key, (n, bq) in mi["bands"].items():
        L.append(f"| score {key} | {n} | {_fmt(bq)} |")
    for key, (n, bq) in mi["rejects"].items():
        L.append(f"| gate_reject {key} | {n} | {_fmt(bq)} |")
    return L


def _render_offers(s: dict[str, Any]) -> list[str]:
    off = s.get("offers") or {"pending": 0, "counts": {}, "groups": {}}
    L = ["", "## Offers & votes", "", f"Pending: {off['pending']}. Approved {off['counts'].get('approved', 0)}, "
         f"declined {off['counts'].get('declined', 0)}, expired {off['counts'].get('expired', 0)}, "
         f"stale {off['counts'].get('stale', 0)}.", "",
         "| group | n resolved | Brier(p) | Brier(q) | hypothetical P&L USD |", "|---|---|---|---|---|"]
    for g, v in off["groups"].items():
        L.append(f"| {g} | {v['n_resolved']} | {_fmt(v['brier_p'])} | {_fmt(v['brier_q'])} | {v['pnl']:.2f} |")
    return L


def _render_calibration(s: dict[str, Any]) -> list[str]:
    L = ["", "## Calibration (p in 10% buckets)", "", "| bucket | n | mean p | hit rate |", "|---|---|---|---|"]
    L += [f"| {c['bucket']} | {c['n']} | {_fmt(c['mean_p'], 3)} | {_fmt(c['hit_rate'], 3)} |" for c in s["calibration"]]
    return L


def _render_pnl(s: dict[str, Any]) -> list[str]:
    L = [
        "",
        f"## Realised P&L (traded; {_tax_desc()})",
        "",
        f"Pre-tax: **{s['pnl_total']:.2f} USD** over {s['pnl_n']} resolved trades; "
        f"tax: {s['pnl_tax']:.2f} USD; after-tax: **{s['pnl_after_tax']:.2f} USD**.",
    ]
    L += [f"- {y}: tax {t:.2f} USD" for y, t in s["pnl_tax_by_year"].items()]
    for title, key in (("Per category", "pnl_by_category"), ("Per stage reason", "pnl_by_reason")):
        L += ["", f"### {title}", "", "| key | n | P&L USD |", "|---|---|---|"]
        L += [f"| {k} | {n} | {v:.2f} |" for k, (n, v) in s[key].items()]
    return L


def _render_counterfactual(s: dict[str, Any]) -> list[str]:
    L = [
        "",
        "## Counterfactual P&L (hypothetical, at stated side/price; 1 USD stake if size missing)",
        "",
        "| stage | n | P&L USD |",
        "|---|---|---|",
    ]
    L += [f"| {k} | {n} | {v:.2f} |" for k, (n, v) in s["counterfactual_by_stage"].items()]
    cfs = s["counterfactual_after_tax"]
    L += ["", f"Counterfactual total: pre-tax {cfs['pre_tax']:.2f}, tax {cfs['tax']:.2f}, after-tax {cfs['after_tax']:.2f} USD."]
    return L


def _render_false_negative_and_lambda(s: dict[str, Any]) -> list[str]:
    n_fn, rate = s["false_negative"]
    return [
        "",
        "## False-negative rate (PROXY)",
        "",
        f"Among {n_fn} resolved gate/triage/research rejects with q, share where |outcome - q| > 0.5: "
        f"{_fmt(rate, 3)}. This is a cheap proxy, not a true missed-edge rate.",
        "",
        "## Fitted lambda",
        "",
        f"argmin Brier of q + lambda(p - q): {_fmt(s['lambda'], 2)}"
        + (" (needs n >= 50)" if s["lambda"] is None else ""),
        "",
    ]


def _render_cost(s: dict[str, Any]) -> list[str]:
    c = s.get("cost")
    L = ["", "## LLM cost", ""]
    if not c or not c["n_calls"]:
        return L + ["No LLM usage rows yet.", ""]
    L += [f"Today: **{c['today']:.4f} USD**; all time: {c['total']:.4f} USD over {c['n_calls']} calls.", "",
          "| day | cost USD |", "|---|---|"]
    L += [f"| {d} | {v:.4f} |" for d, v in c["per_day"].items()]
    think = c.get("thinking_by_role") or {}
    L += ["", "### Cost by role", "", "| role | cost USD | thinking tokens |", "|---|---|---|"]
    L += [f"| {k} | {v:.4f} | {think.get(k, 0)} |" for k, v in c["by_role"].items()]
    L += ["", "### Cost by model", "", "| model | cost USD |", "|---|---|"]
    L += [f"| {k} | {v:.4f} |" for k, v in c["by_model"].items()]
    L += ["", "### Brier per dollar (by model)", "",
          "| model | n scored | Brier(p) - Brier(q) | cost per scored market USD |", "|---|---|---|---|"]
    for m, (n, diff, cpm) in c["brier_per_dollar"].items():
        L.append(f"| {m} | {n} | {_fmt(diff)} | {_fmt(cpm)} |")
    L += ["", f"Rows with unknown price: {c['n_unknown']}."]
    L += [f"- price missing for {m}" for m in c["missing_models"]]
    return L + [""]


def _ci_txt(ci: Any, nd: int = 3) -> str:
    return "" if ci is None else f" [{_fmt(ci[0], nd)}, {_fmt(ci[1], nd)}]"


def _pw_tables(t: dict[str, Any]) -> list[str]:
    L = [f"Noisy markets left out: {t['noisy_markets']}.", "",
         "Researched: did the price move toward our guess? (`toward` = move signed toward p; 90% cluster CI by event)", ""]
    if t["researched"]:
        L += ["| group | checkpoint | n markets | n clusters | n unchanged | share toward (of moved) | mean toward [CI] | mean gap closed |",
              "|---|---|---|---|---|---|---|---|"]
        for g, per in t["researched"].items():
            for cp in CHECKPOINTS:
                v = per.get(cp)
                if v:
                    L.append(f"| {g} | {cp} | {v['n']} | {v['clusters']} | {v['n_unchanged']} | {_fmt(v['share_toward'], 2)} | "
                             f"{_fmt(v['mean'])}{_ci_txt(v['ci'])} | {_fmt(v['gap_closed'], 2)} |")
    else:
        L.append("No researched rows with a direction yet.")
    L += ["", "Filtered: share of markets with a big move (>= 15 points) by 3, 7 and 14 days and by pre_end, "
          "against the `full_research` baseline", ""]
    if t["filtered"]:
        cps = ("3d", "7d", "14d", "pre_end")
        L += ["| group | " + " | ".join(f"n ({c}) | big move by {c} [CI]" for c in cps) + " |",
              "|---|" + "---|---|" * len(cps)]
        for g, per in t["filtered"].items():
            name = f"{g} (baseline)" if g == "full_research" else g
            cells = []
            for c in cps:
                v = per.get(c)
                cells += [str(v["n"]) if v else "0", f"{_fmt(v['mean'], 2)}{_ci_txt(v['ci'], 2)}" if v else "n/a"]
            L.append(f"| {name} | " + " | ".join(cells) + " |")
    else:
        L.append("No filtered rows yet.")
    L += ["", "Traded: mean CLV (later price of the bought side minus entry)", ""]
    if t["traded"]:
        L += ["| checkpoint | n markets | mean clv [CI] |", "|---|---|---|"]
        L += [f"| {cp} | {v['n']} | {_fmt(v['mean'])}{_ci_txt(v['ci'])} |" for cp, v in t["traded"].items()]
    else:
        L.append("No traded rows yet.")
    w = t["worth"]
    L += ["", "Is the early signal worth anything? (resolved researched markets with a 7d row)", ""]
    if not w["n"]:
        L.append("No resolved researched markets with a 7d row yet.")
    else:
        L += ["| n markets | n clusters | 7d move agreed with result (n moved) | Brier(q at 7d) | Brier(q at research) | diff [CI] |",
              "|---|---|---|---|---|---|",
              f"| {w['n']} | {w['clusters']} | {_fmt(w['agree'], 2)} ({w['n_dir']}) | {_fmt(w['brier_qt'])} | "
              f"{_fmt(w['brier_q0'])} | {_fmt(w['diff'])}{_ci_txt(w['ci'])} |"]
    return L


def _render_price_watch(s: dict[str, Any]) -> list[str]:
    p = s.get("price_watch") or {"n_rows": 0}
    L = ["", "## Price watch (early signal, not the final result)", ""]
    if not p["n_rows"]:
        return L + ["No price-watch rows yet.", ""]
    L += ["Price moves after our decision; an early hint, never proof. Resolved results are the final test.", ""]
    if p.get("current"):
        L += [f"### Price watch: current era ({p['current_era']})", ""] + _pw_tables(p["current"]) + [""]
    L += ["### Price watch: all eras", ""] + _pw_tables(p["all"]) + [""]
    return L


def _render_agent_trials(s: dict[str, Any]) -> list[str]:
    t = s.get("agent_trials") or {}
    L = ["", "## Agent directive trials", ""]
    if not t:
        return L + ["No agent directive trial rows yet.", ""]
    L += ["Per agent in trial: Brier(p) - Brier(q) on resolved full-research markets (negative = better than the market)",
          "and the 7d price move toward our guess; 90% cluster CI by event.", "",
          "| agent | arm | n markets | events | Brier(p) - Brier(q) | n 7d | toward 7d |", "|---|---|---|---|---|---|---|"]
    for agent, arms in t.items():
        for arm, v in arms.items():
            tw = v["toward"]
            L.append(
                f"| {agent} | {arm} | {v['n']} | {v['clusters']} | {_fmt(v['brier_diff'])}{_ci_txt(v['ci'])} | "
                f"{tw['n']} | {_fmt(tw['mean'])}{_ci_txt(tw['ci'])} |"
            )
    return L + [""]


def _render_cost_per_market(s: dict[str, Any]) -> list[str]:
    """Long per-market table: rendered last so a size cap drops it first."""
    c = s.get("cost")
    if not c or not c["n_calls"]:
        return []
    L = ["", "## Cost per researched market", "", "| market | cost USD |", "|---|---|"]
    return L + [f"| {k} | {v:.4f} |" for k, v in sorted(c["by_market"].items(), key=lambda kv: -kv[1])] + [""]


def _render_web_filter(s: dict[str, Any]) -> list[str]:
    w = s.get("web_filter")
    L = ["", "## Web evidence filter", ""]
    if not w or not w["n_calls"]:
        return L + ["No web evidence filter rows yet.", ""]
    t = w["total"]
    L.append(
        f"Total: kept {t['kept']}, dropped (no url) {t['dropped_no_url']}, "
        f"dropped (unretrieved url) {t['dropped_unretrieved']}, dropped (no citations) {t['dropped_unverifiable']}; drop rate {_fmt(t['drop_rate'])}."
    )
    L += ["", "| model | kept | dropped no url | dropped unretrieved | dropped no citations | drop rate |", "|---|---|---|---|---|---|"]
    for m, v in w["by_model"].items():
        L.append(f"| {m} | {v['kept']} | {v['dropped_no_url']} | {v['dropped_unretrieved']} | {v['dropped_unverifiable']} | {_fmt(v['drop_rate'])} |")
    return L + [""]


def render_stats(s: dict[str, Any]) -> str:
    L = _render_model_vs_market(s)
    L += _render_brier_by(s, "pipeline era (full research)", "era", "brier_by_era")
    L += _render_brier_by(s, "category group (full research)", "category_group", "brier_by_category_group")
    L += _render_brier_by(s, "evidence source", "evidence_source", "brier_by_evidence_source")
    L += _render_judge_arms(s)
    L += _render_judge_model_arms(s)
    L += _render_prior_kinds(s)
    L += _render_confidence_signals(s)
    L += _render_brier_by(s, "runner backend", "runner_backend", "brier_by_runner_backend")
    L += _render_brier_by(s, "model", "model", "brier_by_model")
    L += _render_brier_by(s, "provider", "provider", "brier_by_provider")
    for section in (
        _render_shadow, _render_signal_coverage, _render_triage_shadow,
        _render_gate_flags, _render_integrity, _render_price_watch, _render_agent_trials, _render_offers, _render_calibration,
        _render_pnl, _render_counterfactual, _render_false_negative_and_lambda, _render_cost,
        _render_web_filter, _render_cost_per_market,
    ):
        L += section(s)
    return "\n".join(L)


def write_stats(vault: ObsidianManager, rows: list[dict[str, Any]] | None = None) -> None:
    """Render ``00_System/stats.md``; pass ``rows`` to reuse an already-scanned ledger."""
    if rows is None:
        rows = list(ledger.iter_rows(vault))
    from orchestrator.llm.usage import iter_price_watch, iter_usage, iter_web_filter

    path = vault._dirs["system"] / "stats.md"
    usage = iter_usage(vault._base)
    path.write_text(render_stats(
        compute_stats(rows, usage, iter_web_filter(vault._base), iter_price_watch(vault._base))), encoding="utf-8")
