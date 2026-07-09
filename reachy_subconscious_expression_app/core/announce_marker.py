"""Activity / last-announce marker — single path for writers + readers.

Historically every caller hard-coded ``/tmp/announce/last.ts``. That is still
the default (tmpfs IPC, wiped on reboot — correct for a live "what just
happened" chip), but the path is now:

1. ``REACHY_ANNOUNCE_MARKER_FILE`` env override (tests + advanced ops)
2. default ``/tmp/announce/last.ts``

File shape (two lines)::

    <unix-ts>\\n
    <message>\\n
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

# Default remains the long-standing live contract so existing deployments
# and operator greps keep working without env changes.
DEFAULT_ANNOUNCE_MARKER = Path("/tmp/announce/last.ts")
ENV_ANNOUNCE_MARKER = "REACHY_ANNOUNCE_MARKER_FILE"


def announce_marker_path() -> Path:
    """Resolved marker path (env override or default)."""
    raw = os.environ.get(ENV_ANNOUNCE_MARKER, "").strip()
    return Path(raw) if raw else DEFAULT_ANNOUNCE_MARKER


def write_announce_marker(message: str, *, path: Path | None = None) -> bool:
    """Write the activity marker. Best-effort; never raises. Returns success."""
    text = (message or "").strip()
    if not text:
        return False
    p = path or announce_marker_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"{time.time()}\n{text}\n", encoding="utf-8")
        return True
    except Exception:
        return False


def read_announce_marker(*, path: Path | None = None) -> dict[str, Any] | None:
    """Parse the marker into ``{timestamp, message}`` or None if missing/malformed."""
    p = path or announce_marker_path()
    try:
        if not p.exists():
            return None
        lines = p.read_text(encoding="utf-8").strip().splitlines()
        if len(lines) < 2:
            return None
        return {"timestamp": lines[0], "message": lines[1]}
    except Exception:
        return None
