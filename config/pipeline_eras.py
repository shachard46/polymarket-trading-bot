"""Pipeline eras: changes that alter what the research ``p`` means. Ordered by UTC start.

New entries are added through the blueprint process (``scout_quick`` = deploy time of the scout_v1 quick stage).
"""
from __future__ import annotations

from datetime import datetime, timezone

PIPELINE_ERAS: tuple[tuple[str, str], ...] = (
    ("1970-01-01T00:00:00Z", "old"),
    ("2026-11-19T21:08:00Z", "crux_v1"),
    ("2026-11-20T16:47:00Z", "crux_conf_v1"),
    ("2026-11-21T14:05:00Z", "judge_ab"),
    ("2026-11-22T13:02:00Z", "judge_fix"),
    ("2026-11-29T19:01:00Z", "scout_quick"),  # deploy of scout_v1 quick stage + stage 1/2 labels
)


def _parse(ts: str) -> datetime:
    dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def era_for_ts(ts: str) -> str:
    """Era name for a UTC ISO timestamp (the latest era whose start is <= ``ts``). Unparsable ``ts`` raises."""
    when = _parse(ts)
    name = PIPELINE_ERAS[0][1]
    for start, era in PIPELINE_ERAS:
        if _parse(start) <= when:
            name = era
    return name
