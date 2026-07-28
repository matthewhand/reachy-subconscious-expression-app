"""M20.8 — quiet mode (batched non-critical notifications).

Split out of the M20 god-module (M52 refactor) — PURE re-org, no behaviour
change.

When quiet mode is active, the drainer SKIPS non-critical notifications
(low/medium/high urgency) without marking them delivered. They accumulate
in the queue. Critical urgency still drains during quiet (bypasses quiet
batching) so emergencies (fire/leak/alarm) are not held. Spoken output
still requires Announcement TTS (master gate); drain ≠ guaranteed speech.

When the quiet window EXPIRES, the next drainer tick collects the still-
pending notifications and (if 2+) builds ONE batched-summary MotionDesire
instead of the usual one-per-tick. All batched items are then marked
delivered+ack'd and a fresh quiet window is opened.

State lives in a single epoch-int file (M51: ~/.local/state/reachy/quiet-until;
env REACHY_QUIET_FILE wins). If missing, quiet mode is OFF. If present + > now,
drainer is in quiet mode. Tests substitute the path via the module-level
QUIET_FILE — which is re-exported on the package, so `_quiet_file()` reads it
back through the package object.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

from .models import (NotificationClassification, NotificationRequest,
                     effective_urgency)
from ..core.state_paths import persistent_path as _persistent_path


QUIET_FILE = _persistent_path("REACHY_QUIET_FILE", "quiet-until")
DEFAULT_QUIET_WINDOW_S = 1800   # 30 minutes


def _pkg():
    """Lazy package handle so a test `monkeypatch.setattr(notif_mod,
    "QUIET_FILE", p)` is observed by `_quiet_file()` at call time."""
    import reachy_subconscious_expression_app.notifications as _n
    return _n


def _quiet_file() -> Path:
    """Indirection so tests can monkeypatch QUIET_FILE between calls."""
    return getattr(_pkg(), "QUIET_FILE", QUIET_FILE)


def quiet_mode_until() -> float | None:
    """Return the epoch float quiet mode is set to expire at, or None
    if no quiet file exists / it can't be parsed."""
    p = _quiet_file()
    if not p.exists():
        return None
    try:
        return float(p.read_text().strip())
    except Exception:
        return None


def quiet_mode_active(now: float | None = None) -> bool:
    """True iff a quiet file exists AND its epoch is strictly > now."""
    until = quiet_mode_until()
    if until is None:
        return False
    n = now if now is not None else time.time()
    return until > n


def set_quiet_window(seconds: float = DEFAULT_QUIET_WINDOW_S) -> float:
    """Write `now + seconds` into the quiet file, creating parents.
    Returns the new `until` epoch."""
    p = _quiet_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    until = time.time() + float(seconds)
    # Atomic write (M24 QA 2026-06-10 finding 7): a drainer read landing in
    # a write_text truncation window parsed "" as quiet-off and could leak
    # one non-critical announcement mid-quiet.
    tmp = p.with_suffix(p.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as _f:
        _f.write(str(until))
        _f.flush()
        os.fsync(_f.fileno())
    os.replace(tmp, p)
    return until


def clear_quiet_mode() -> bool:
    """Delete the quiet file if present. Returns True if a file was
    actually removed."""
    p = _quiet_file()
    if not p.exists():
        return False
    try:
        p.unlink()
        return True
    except FileNotFoundError:
        return False


def _is_critical(req: NotificationRequest,
                 classified: NotificationClassification | None = None) -> bool:
    """Quiet-mode bypass predicate. Only `critical` skips the gate; high
    is loud but still batchable. M24 QA 2026-06-10 (finding 5): takes the
    HIGHER of request + classified urgency, so an LLM downgrade can't mute
    an explicit critical and an LLM upgrade gains the bypass."""
    return effective_urgency(
        req.urgency,
        classified.urgency if classified else None) == "critical"
