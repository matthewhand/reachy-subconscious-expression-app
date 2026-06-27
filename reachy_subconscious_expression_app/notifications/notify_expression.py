"""Notification-expression toggle — DEFAULT ON.

A notification normally carries a body gesture (curious1 for inform,
thoughtful1 for reminders, a content-cued sequence for spoken ones). When
this toggle is OFF the gesture is dropped and the notification is
**speech-only** (a silent/gesture-only notification then plays nothing and
just stores its content for the next conversation, as it already does).

We deliberately do NOT probe whether the motors are "busy": the desires queue
+ single motor owner (M1.7) already serialize every gesture so a notification
never plays on top of another, and guard mode already runs the executor
``tts_only`` so a notification is speech-only during a patrol for free. So the
only knob worth exposing is "do notifications express at all" — ON by default
(expressive), OFF for a quieter speech-only mode.

Persistent flag (survives reboot): ``{"enabled": bool}``. The drainer re-reads
it live, so a toggle takes effect on the next notification with no restart.
Env override of the flag path: ``REACHY_NOTIFY_EXPRESSION_FILE``.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from ..core.state_paths import persistent_path

log = logging.getLogger("notify.expression")

# DEFAULT ON — notifications are expressive unless an operator turns it off.
DEFAULT_ENABLED = True

NOTIFY_EXPRESSION_FILE: Path = persistent_path(
    "REACHY_NOTIFY_EXPRESSION_FILE", "notify-expression"
)


def enabled() -> bool:
    """Whether notification gestures are on (default True).

    A malformed/missing file reads back as the default (ON) so a corrupt flag
    never silently strips every notification gesture."""
    try:
        return bool(json.loads(NOTIFY_EXPRESSION_FILE.read_text())["enabled"])
    except (FileNotFoundError, OSError, ValueError, TypeError, KeyError):
        return DEFAULT_ENABLED


def set_enabled(value: bool) -> bool:
    """Persist the toggle (atomic). Returns success."""
    p = NOTIFY_EXPRESSION_FILE
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + f".tmp.{os.getpid()}")
        with open(tmp, "w", encoding="utf-8") as _f:
            _f.write(json.dumps({"enabled": bool(value)}))
            _f.flush()
            os.fsync(_f.fileno())
        os.replace(tmp, p)
        log.info("notify-expression set: enabled=%s", bool(value))
        return True
    except OSError:
        log.warning("notify_expression set_enabled write to %s failed", p,
                    exc_info=True)
        return False
