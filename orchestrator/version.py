"""Code version stamped on every ledger row: env ``PMBOT_CODE_VERSION``, else git short hash, else ``unknown``."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_cached: str | None = None


def _git_short_hash() -> str | None:
    try:
        out = subprocess.run(
            ["git", "-c", f"safe.directory={_ROOT}", "rev-parse", "--short", "HEAD"],
            cwd=_ROOT, capture_output=True, text=True, timeout=5, check=False,
        )
    except Exception:  # noqa: BLE001 - never break a ledger write
        return None
    value = (out.stdout or "").strip()
    return value if out.returncode == 0 and value else None


def code_version() -> str:
    """Resolved once, then cached. Never raises."""
    global _cached
    if _cached is None:
        env = (os.environ.get("PMBOT_CODE_VERSION") or "").strip()
        _cached = env or _git_short_hash() or "unknown"
    return _cached


def reset_cache() -> None:
    """Tests only."""
    global _cached
    _cached = None
