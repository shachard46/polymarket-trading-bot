"""Built-in Discord front-end for the concierge outbox (separate process, never imported by the Hub).

Run: ``python3 -m orchestrator.discord_bot``. It relays ``06_Concierge/outbox`` offers, digests and
directive proposals to one channel, turns owner button clicks into ``inbox/vote-<id>.json`` files and
answers owner questions read-only. It never trades and never touches knobs; the Hub validates votes.

Env: ``DISCORD_BOT_TOKEN``, ``DISCORD_CHANNEL_ID``, ``DISCORD_OWNER_ID`` (all required),
``CONCIERGE_TZ`` (default UTC), ``CONCIERGE_QUIET_HOURS`` (e.g. ``23-07``), ``CONCIERGE_POLL_SEC``.
The outbox marker ``outbox/_posted.json`` lists the file names already posted.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import textwrap
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from obsidian_utils import write_json_atomic
from obsidian_utils import read_json as _read_json
from orchestrator import notify

log = logging.getLogger(__name__)

POSTED_FILE = "_posted.json"
MAX_MSG = 1900  # Discord hard limit is 2000
QA_MAX_CONTEXT_CHARS = 24000
QA_LEDGER_ROWS = 40
_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,80}")
_VOTE_ID_PREFIX = "vote:"  # button custom_id = vote:<yes|no>:<id>

_FALLBACK_QA_PROMPT = (
    "You are the read-only Q&A front-end of a Polymarket paper-trading research bot. Answer ONLY from the "
    "context provided (stats.md, ledger rows, research notes). Quote only numbers that appear in the context, "
    "naming the source. If the context does not contain the answer, say so. Never invent, estimate or "
    "extrapolate. Never claim a trade happened unless the context says so. You cannot trade, vote or change "
    "settings."
)


# ---------------------------------------------------------------- pure helpers


def _s(value: Any) -> str:
    return "n/a" if value is None or value == "" else str(value)


def _clip(text: str, limit: int = MAX_MSG) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


def is_owner(user_id: Any, owner_id: Any) -> bool:
    try:
        return int(user_id) == int(owner_id)
    except (TypeError, ValueError):
        return False


def is_expired(expires_at: Any, now: datetime | None = None) -> bool:
    exp = notify.parse_ts(expires_at)
    if exp is None:
        return False
    return (now or datetime.now(tz=timezone.utc)) > exp


def in_quiet_hours(spec: str | None, now: datetime | None = None, tz: str | None = None) -> bool:
    """``spec`` is ``HH-HH`` (start inclusive, end exclusive, may wrap midnight) in timezone ``tz``."""
    m = re.fullmatch(r"\s*(\d{1,2})\s*-\s*(\d{1,2})\s*", spec or "")
    if not m:
        return False
    start, end = int(m.group(1)) % 24, int(m.group(2)) % 24
    now = now or datetime.now(tz=timezone.utc)
    try:
        from zoneinfo import ZoneInfo

        now = now.astimezone(ZoneInfo(tz)) if tz else now.astimezone(timezone.utc)
    except Exception:  # noqa: BLE001 - bad tz name: fall back to UTC
        now = now.astimezone(timezone.utc)
    h = now.hour
    if start == end:
        return False
    return start <= h < end if start < end else (h >= start or h < end)


_FLAG_WORDS = {
    "ramp": "price ramped up recently",
    "top1_wallet": "one wallet holds a large share",
    "two_sided_wash": "possible wash trading",
    "stale": "few recent trades",
    "vol_spike": "unusual volume spike",
    "liq_to_depth": "thin order book relative to liquidity",
    "ask_wall": "large sell wall",
    "young": "very new market",
    "ramp_thin": "thin-volume price ramp",
    "wallet_dominated": "dominated by a single wallet",
    "rules_changed": "rules were changed",
    "disputed_before": "disputed before",
}


def _humanize(code: Any) -> str:
    code = str(code).strip()
    return _FLAG_WORDS.get(code) or code.replace("_", " ").replace("-", " ").lower()


def _num(value: Any) -> float | None:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if f == f else None


def _trim(x: float, nd: int = 1) -> str:
    s = f"{x:.{nd}f}"
    return s.rstrip("0").rstrip(".") if "." in s else s


def _pct(value: Any) -> str | None:
    v = _num(value)
    return None if v is None else f"{_trim(v * 100)}%"


def _cents(value: Any) -> str | None:
    v = _num(value)
    return None if v is None else f"{_trim(v * 100)}¢"


def _usd(value: Any) -> str | None:
    v = _num(value)
    return None if v is None else f"${v:,.2f}"


def _short(text: Any, limit: int = 220) -> str:
    """Cut at a sentence end if one fits, else at a word boundary; never mid-word."""
    text = " ".join(str(text).split())
    if len(text) <= limit:
        return text
    head = text[:limit]
    ends = [m.end() for m in re.finditer(r"[.!?](?=\s)", head)]
    if ends and ends[-1] >= limit * 0.4:
        return head[: ends[-1]]
    if text[limit] != " " and " " in head:
        head = head.rsplit(" ", 1)[0]
    return head.rstrip(" ,;:-–") + "…"


def _background(text: Any, limit: int = 300) -> str:
    """First 1-2 whole sentences of the stored market description (verbatim), at most ``limit`` chars."""
    text = " ".join(str(text or "").split())
    if not text:
        return ""
    sentences = re.findall(r".+?(?:[.!?](?=\s|$)|$)", text)
    out = ""
    for s in (x.strip() for x in sentences[:2]):
        if len(out) + len(s) + 1 <= limit:
            out = (out + " " + s).strip()
        else:
            break
    return out or _short(text, limit)


def _tz(tz: str | None = None):
    name = tz or os.environ.get("CONCIERGE_TZ") or None
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name) if name else timezone.utc
    except Exception:  # noqa: BLE001 - bad tz name: UTC
        return timezone.utc


def _fmt_date(value: Any) -> str | None:
    ts = notify.parse_ts(value) if value else None
    return None if ts is None else f"{ts.strftime('%b')} {ts.day}"


def _fmt_expiry(value: Any, now: datetime | None = None, tz: str | None = None) -> str | None:
    exp = notify.parse_ts(value) if value else None
    if exp is None:
        return None
    now = now or datetime.now(tz=timezone.utc)
    local = exp.astimezone(_tz(tz))
    clock = f"{local.strftime('%H:%M')} {local.tzname() or 'UTC'}"
    secs = (exp - now).total_seconds()
    if secs <= 0:
        return f"expired ({clock})"
    mins = int(secs // 60)
    rel = f"{mins // 60}h" if mins >= 60 else f"{max(mins, 1)}m"
    return f"expires in {rel} ({clock})"


def render_offer(offer: dict[str, Any], now: datetime | None = None, tz: str | None = None) -> str:
    approval = offer.get("mode") == "approval"
    side = str(offer.get("side") or "").upper() or "?"
    title = offer.get("question") or offer.get("title") or offer.get("market_id") or offer.get("offer_id") or "unknown market"
    head = f'**Paper trade: {side} on "{_short(title, 200)}"**'
    if offer.get("url"):
        head += f" <{offer['url']}>"
    lines = [head]
    bg = _background(offer.get("description"))
    if bg:
        lines.append(bg)

    bits = []
    cents = _cents(offer.get("ask") if offer.get("ask") is not None else offer.get("price"))
    bits.append(f"Buy {side} at {cents}" if cents else f"Buy {side}")
    size = _usd(offer.get("allocation_usd"))
    shares = _num(offer.get("shares"))
    if size:
        bits.append(size + (f" ({shares:,.0f} shares)" if shares is not None else ""))
    closes = _fmt_date(offer.get("end_date"))
    if closes:
        bits.append(f"closes {closes}")
    lines.append(" · ".join(bits))

    p, q, edge = _pct(offer.get("p")), _pct(offer.get("q_entry")), _num(offer.get("edge"))
    if p:
        est = f"Our estimate: {p} YES"
        lo, hi = _num(offer.get("p_low")), _num(offer.get("p_high"))
        if lo is not None and hi is not None:
            est += f" (range {_trim(lo * 100, 0)}–{_trim(hi * 100, 0)}%)"
        level = offer.get("confidence_level")
        if level:
            reasons = offer.get("confidence_reasons") or []
            top = f" ({_short(str(reasons[0]))})" if reasons else ""
            est += f" · Confidence: {level}{top}"
        if q:
            est += f" · Market: {q} YES"
        if edge is not None and edge > 0:
            word = "overpriced" if side == "NO" else "underpriced"
            est += f" → we think YES is {word} by ~{_trim(edge * 100, 0)} points after costs"
        lines.append(est)

    bull = [_short(x) for x in (offer.get("evidence_bull") or []) if x]
    bear = [_short(x) for x in (offer.get("evidence_bear") or []) if x]
    why = [f"• For: {x}" for x in bull[:1]] + [f"• Against: {x}" for x in bear[:1]]
    if len(why) < 3:
        why += [f"• For: {x}" for x in bull[1:2]] + [f"• Against: {x}" for x in bear[1:2]]
    if not why and offer.get("evidence_summary"):
        why = [f"• {_short(offer['evidence_summary'], 300)}"]
    if why:
        lines.append("Why:\n" + "\n".join(why[:3]))

    risk = str(offer.get("manipulation_risk") or "").strip().lower()
    risk = "" if risk in ("unknown", "none", "n/a") else risk
    flags = offer.get("integ_flags") or []
    if isinstance(flags, str):
        flags = [flags]
    if risk or flags:
        txt = f"Risk check: {risk} manipulation risk" if risk else "Risk check"
        if flags:
            txt += "; notes: " + ", ".join(_humanize(f) for f in flags)
        lines.append(txt)

    if approval:
        exp = _fmt_expiry(offer.get("expires_at"), now, tz)
        lines.append("**Approve this paper trade? Tap Yes or No**" + (f" · {exp}" if exp else ""))
    else:
        lines.append("Already placed as a paper trade — no action needed.")
    ref = str(offer.get("offer_id") or offer.get("market_id") or "")
    if ref:
        lines.append(f"-# ref {ref[:6]}…" if len(ref) > 6 else f"-# ref {ref}")
    return _clip("\n".join(lines))


def render_digest(d: dict[str, Any]) -> str:
    rejects = d.get("integrity_rejects") or {}
    rej = ", ".join(f"{_humanize(k)}: {v}" for k, v in sorted(rejects.items())) or "none"
    day = _fmt_date(d.get("date")) or _s(d.get("date"))
    lines = [f"**Daily update · {day}**"]
    pnl = _usd(d.get("realised_pnl_after_tax"))
    cf = _usd(d.get("counterfactual_pnl_after_tax"))
    if pnl:
        lines.append(f"Profit/loss so far (paper, after tax): {pnl}")
    if cf:
        lines.append(f"If we had taken every skipped opportunity too: {cf}")
    bp, bq = _num(d.get("brier_p")), _num(d.get("brier_q"))
    if bp is not None and bq is not None:
        lines.append(f"Forecast accuracy (lower is better): ours {bp:.3f} vs market {bq:.3f}")
    if d.get("n_resolved") is not None:
        week = d.get("resolved_this_week")
        lines.append(f"Markets settled: {_s(d.get('n_resolved'))}" + (f" ({_s(week)} this week)" if week is not None else ""))
    counts = [f"{label}: {d[k]}" for k, label in (("new_trades", "New paper trades"), ("new_offers", "new offers")) if d.get(k) is not None]
    if counts:
        lines.append(" · ".join(counts))
    lines.append(f"Markets skipped for integrity concerns: {rej}")
    if d.get("pending_directive_proposal"):
        lines.append(f"Waiting on your vote: strategy change {_s(d.get('pending_directive_proposal'))}")
    return _clip("\n".join(lines))


def parse_directive(text: str) -> tuple[dict[str, str], str]:
    """Split ``directive-vN.md`` into (flat frontmatter, body)."""
    meta: dict[str, str] = {}
    body = text
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) == 3:
            for line in parts[1].splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    meta[k.strip()] = v.strip()
            body = parts[2]
    return meta, body.strip()


def _sections(body: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    cur = None
    for line in body.splitlines():
        if line.startswith("## "):
            cur = line[3:].strip()
            out[cur] = []
        elif cur is not None:
            out[cur].append(line)
    return out


def _wrap(prefix: str, text: str, width: int = 110) -> list[str]:
    """Words wrapped into whole lines, so a later cut only ever drops full lines."""
    lines = textwrap.wrap(" ".join(text.split()), width=width) or [""]
    return [prefix + lines[0]] + lines[1:]


def render_directive(text: str) -> str:
    """Discord message for a proposal: What, Why, Expected effect, one line per hypothesis (numbers computed by
    code), the changes, and a footer.

    The change lines (knobs, sections, trial decisions) are ALWAYS kept, so the owner never votes on changes he did
    not see. Over the limit, content goes in this order: Why, the long form of each numbers line (statement and
    wording, leaving ``effect [CI] | n= events= runs=``), Expected effect, the numbers, What. If the changes alone
    are still too long, each section line is cut to one line and the message points to the full proposal file.
    Whole lines only: a number is never cut in the middle.
    """
    meta, body = parse_directive(text)
    exp = _fmt_expiry(meta.get("expires_at")) or f"expires {_s(meta.get('expires_at'))}"
    head = f"**Proposed strategy change** (ref {_s(meta.get('proposal_id'))}) · {exp}"
    secs = _sections(body)
    footer = ["Ask me about this proposal.", "**Approve this change? Tap Yes or No**"]
    if "What" not in secs:  # older proposal layout
        return _clip(head + "\n" + body + "\n**Approve this change? Tap Yes or No**")

    def para(name: str) -> str:
        return " ".join(l.strip() for l in secs.get(name, []) if l.strip())

    numbers = [l.split("compact:", 1)[1].strip() for l in secs.get("Numbers from the data (computed by code)", [])
               if "compact:" in l]
    changes = [l.rstrip() for l in secs.get("Changes", []) if l.startswith("- ")]
    full_name = f"{_s(meta.get('proposal_id'))}.md"

    def short_number(n: str) -> str:  # "h1 statement | effect +x [lo, hi] (what it means) | n= events= runs="
        parts = [x.strip() for x in n.split(" | ")]
        if len(parts) < 3:
            return n
        return " | ".join([parts[0].split(" ", 1)[0], re.sub(r"\s*\(.*\)$", "", parts[1])] + parts[2:])

    state = {"why": True, "expected": True, "numbers": "long", "what": True, "changes": "full"}

    def build() -> str:
        lines = [head, ""]
        if state["what"]:
            lines += ["**What**"] + _wrap("", para("What")) + [""]
        if state["why"] and para("Why"):
            lines += ["**Why**"] + _wrap("", para("Why")) + [""]
        if state["expected"] and para("Expected effect"):
            lines += ["**Expected effect**"] + _wrap("", para("Expected effect")) + [""]
        if state["numbers"] and numbers:
            nums = numbers if state["numbers"] == "long" else [short_number(n) for n in numbers]
            lines += ["**Numbers from the data (computed by code)**"] + ["- " + n for n in nums] + [""]
        if changes:
            ch = changes if state["changes"] == "full" else [
                c if re.match(r"- \w+: ", c) and "Section for" not in c else (c[:120].rstrip() + ("..." if len(c) > 120 else ""))
                for c in changes]
            lines += ["**Changes**"] + ch + [""]
        if state["changes"] != "full" or not (state["why"] and state["expected"] and state["numbers"] == "long"
                                               and state["what"]):
            lines += [f"Full proposal: {full_name}"]
        return "\n".join(lines + footer)

    for key, value in (("why", False), ("numbers", "short"), ("expected", False), ("numbers", ""),
                       ("changes", "short"), ("what", False)):
        if len(build()) <= MAX_MSG:
            break
        state[key] = value
    return build()


def load_posted(outbox: Path) -> set[str]:
    data = _read_json(outbox / POSTED_FILE)
    return {str(x) for x in data} if isinstance(data, list) else set()


def save_posted(outbox: Path, posted: set[str]) -> None:
    write_json_atomic(outbox / POSTED_FILE, sorted(posted))


def pending_posts(outbox: Path, posted: set[str]) -> list[Path]:
    """Outbox files not yet posted: offers, digests, directive proposals (top level only), oldest name first."""
    found: list[Path] = []
    for pattern in ("offer-*.json", "digest-*.json", "directive-*.md"):
        found += [p for p in outbox.glob(pattern) if p.is_file() and p.name not in posted]
    return sorted(found, key=lambda p: p.name)


def post_kind(path: Path) -> str:
    return path.name.split("-", 1)[0]  # offer | digest | directive


def item_id(path: Path, data: dict[str, Any] | None = None) -> str:
    """Vote id: offer_id for offers, ``directive-v<N>`` for proposals."""
    if post_kind(path) == "offer":
        return str((data or {}).get("offer_id") or path.stem[len("offer-"):])
    return path.stem


def needs_vote(path: Path, data: dict[str, Any] | None = None) -> bool:
    kind = post_kind(path)
    return kind == "directive" or (kind == "offer" and (data or {}).get("mode") == "approval")


def write_vote(inbox: Path, vote_id: str, vote: str, user_id: Any, owner_id: Any) -> Path | None:
    """Write ``vote-<id>.json`` (never overwrites). ``None`` if not the owner, bad input or already voted."""
    vote = str(vote).strip().lower()
    if not is_owner(user_id, owner_id) or vote not in ("yes", "no") or not _ID_RE.fullmatch(str(vote_id)):
        return None
    path = inbox / f"vote-{vote_id}.json"
    if path.exists() or (inbox / "_done" / path.name).exists():
        return None
    key = "proposal_id" if vote_id.startswith(notify.DIRECTIVE_ID_PREFIX) else "offer_id"
    write_json_atomic(path, {key: vote_id, "vote": vote})
    return path


def qa_system_prompt(agents_md: Path | None = None) -> str:
    """The ``## Q&A mode`` section of the concierge AGENTS.md, else the built-in prompt."""
    try:
        path = agents_md or Path(__file__).resolve().parent.parent / "agents_blueprint" / "concierge" / "AGENTS.md"
        text = path.read_text(encoding="utf-8")
        m = re.search(r"^## Q&A mode\s*\n(.*?)(?=^## |\Z)", text, re.S | re.M)
        if m and m.group(1).strip():
            return m.group(1).strip()
    except OSError:
        pass
    return _FALLBACK_QA_PROMPT


def _proposal_context(vault: Any, question: str) -> list[str]:
    """The open proposal file and the notebook entries it cites, when the question names a proposal."""
    if not re.search(r"proposal|directive-v\d+", question, re.I):
        return []
    parts: list[str] = []
    try:
        outbox = notify.outbox_dir(vault)
        files = sorted(outbox.glob("directive-v*.md"), key=lambda p: p.stat().st_mtime)
        named = [n.lower() for n in re.findall(r"directive-v\d+(?:-[A-Za-z0-9]+)*", question, re.I)]
        if named:
            files = [p for p in files if any(p.stem == n or p.stem.startswith(n + "-") for n in named)] or files
        if not files:
            return []
        path = files[-1]
        parts.append(f"## open proposal {path.stem}\n" + path.read_text(encoding="utf-8"))
        pending = notify.read_json(outbox / "_pending" / f"{path.stem}.json") or {}
        ids = set(pending.get("hypothesis_ids") or [])
        entries = [h.model_dump_json() for h in vault.read_notebook().hypotheses if h.id in ids]
        if entries:
            parts.append("## notebook entries cited by the proposal\n" + "\n".join(entries))
    except Exception:  # noqa: BLE001 - Q&A never fails on this
        log.warning("qa: proposal context unreadable")
    return parts


def build_qa_context(vault: Any, question: str, max_chars: int = QA_MAX_CONTEXT_CHARS) -> str:
    """stats.md + last ledger rows + research notes for market ids named in ``question``; size-capped."""
    from orchestrator import ledger

    parts: list[str] = _proposal_context(vault, question)
    try:
        stats_path = vault._dirs["system"] / "stats.md"
        if stats_path.exists():
            parts.append("## stats.md\n" + stats_path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        log.warning("qa: stats.md unreadable")
    try:
        rows = list(ledger.iter_rows(vault))[-QA_LEDGER_ROWS:]
        parts.append("## ledger (last %d rows)\n" % len(rows) + "\n".join(json.dumps(r, default=str) for r in rows))
    except Exception:  # noqa: BLE001
        log.warning("qa: ledger unreadable")
    seen: set[str] = set()
    for mid in re.findall(r"0x[0-9a-fA-F]{6,}|\b\d{5,}\b", question):
        if mid in seen:
            continue
        seen.add(mid)
        try:
            path = vault.market_file(mid, "active")
            if path is not None:
                parts.append(f"## research note {mid}\n" + path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - bad id or unreadable note
            continue
    ctx = "\n\n".join(parts)
    return ctx if len(ctx) <= max_chars else ctx[:max_chars] + "\n[context truncated]"


def answer_question(vault: Any, question: str) -> str:
    """One read-only direct-backend call (blocking). ``complete`` is imported lazily."""
    from orchestrator.direct_runner import complete

    user_text = f"Context:\n{build_qa_context(vault, question)}\n\nQuestion: {question}"
    return _clip(str(complete(role="concierge", system_prompt=qa_system_prompt(), user_text=user_text)) or "(no answer)")


# ---------------------------------------------------------------- discord shell (untested)


def _env_required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"{name} is required")
    return value


def build_vote_view(discord: Any, vote_id: str, inbox: Path, owner_id: int, disabled: bool = False) -> Any:
    """Persistent Yes/No view (timeout=None, stable custom_ids ``vote:<yes|no>:<id>``)."""

    class VoteButton(discord.ui.Button):
        def __init__(self, choice: str):
            super().__init__(
                label=choice.capitalize(),
                style=discord.ButtonStyle.success if choice == "yes" else discord.ButtonStyle.danger,
                custom_id=vote_custom_id(choice, vote_id),
                disabled=disabled,
            )
            self.choice = choice

        async def callback(self, interaction: Any) -> None:
            if not is_owner(interaction.user.id, owner_id):
                await interaction.response.defer()  # ignore non-owner silently
                return
            path = await asyncio.to_thread(write_vote, inbox, vote_id, self.choice, interaction.user.id, owner_id)
            note = f"Voted {self.choice.upper()}" if path else "Vote not recorded (already voted or invalid)"
            content = (interaction.message.content if interaction.message else "") or ""
            done = build_vote_view(discord, vote_id, inbox, owner_id, disabled=True)
            await interaction.response.edit_message(content=_clip(content + f"\n\n{note}"), view=done)

    view = discord.ui.View(timeout=None)
    for choice in ("yes", "no"):
        view.add_item(VoteButton(choice))
    return view


def vote_custom_id(choice: str, vote_id: str) -> str:
    return f"{_VOTE_ID_PREFIX}{choice}:{vote_id}"[:100]


def main() -> None:  # pragma: no cover - thin discord.py shell
    import discord
    from discord.ext import tasks

    from obsidian_utils import ObsidianManager

    token = _env_required("DISCORD_BOT_TOKEN")  # never logged
    channel_id = int(_env_required("DISCORD_CHANNEL_ID"))
    owner_id = int(_env_required("DISCORD_OWNER_ID"))
    tz = os.environ.get("CONCIERGE_TZ") or None
    quiet = os.environ.get("CONCIERGE_QUIET_HOURS") or None
    logging.basicConfig(level=logging.INFO)

    vault = ObsidianManager()
    outbox, inbox = notify.outbox_dir(vault), notify.inbox_dir(vault)

    def vote_view(vote_id: str) -> Any:
        return build_vote_view(discord, vote_id, inbox, owner_id)

    intents = discord.Intents.default()
    intents.message_content = True

    class Bot(discord.Client):
        async def setup_hook(self) -> None:
            # persistent views survive restarts: re-register buttons for still-open posted items
            for path in list(outbox.glob("offer-*.json")) + list(outbox.glob("directive-*.md")):
                data = notify.read_json(path) if path.suffix == ".json" else parse_directive(path.read_text("utf-8"))[0]
                if needs_vote(path, data if path.suffix == ".json" else None) and not is_expired((data or {}).get("expires_at")):
                    self.add_view(vote_view(item_id(path, data if path.suffix == ".json" else None)))
            relay.start()

        async def on_message(self, msg: discord.Message) -> None:
            if msg.author.id != owner_id or self.user is None or msg.author.id == self.user.id:
                return  # only the owner may ask
            if not (isinstance(msg.channel, discord.DMChannel) or msg.channel.id == channel_id):
                return
            question = msg.content.strip()
            if not question:
                return
            async with msg.channel.typing():
                try:
                    reply = await asyncio.to_thread(answer_question, vault, question)
                except Exception:  # noqa: BLE001
                    log.exception("qa failed")
                    reply = "Q&A unavailable right now."
            await msg.reply(reply, mention_author=False)

    client = Bot(intents=intents)

    @tasks.loop(seconds=notify.poll_sec())
    async def relay() -> None:
        try:
            channel = client.get_channel(channel_id) or await client.fetch_channel(channel_id)
            posted = load_posted(outbox)
            for path in pending_posts(outbox, posted):
                kind = post_kind(path)
                if kind == "digest" and in_quiet_hours(quiet, tz=tz):
                    continue  # digests wait; offers/proposals expire so they go out
                if kind == "directive":
                    text = path.read_text(encoding="utf-8")
                    meta = parse_directive(text)[0]
                    data, content = None, render_directive(text)
                    expiry = meta.get("expires_at")
                else:
                    data = notify.read_json(path)
                    if data is None:
                        continue
                    content = render_offer(data) if kind == "offer" else render_digest(data)
                    expiry = data.get("expires_at")
                view = vote_view(item_id(path, data)) if needs_vote(path, data) and not is_expired(expiry) else None
                await channel.send(content, view=view) if view else await channel.send(content)
                posted.add(path.name)
                save_posted(outbox, posted)
        except Exception:  # noqa: BLE001 - keep the loop alive
            log.exception("relay tick failed")

    @relay.before_loop
    async def _before_relay() -> None:
        await client.wait_until_ready()

    client.run(token, log_handler=None)


if __name__ == "__main__":
    main()
