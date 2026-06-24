"""Listening master switch — the wake-word mic on/off gate.

When OFF, the guardian keeps the wake-word listener PAUSED regardless of
lifecycle state: the robot stops responding to wake-words entirely (a true
"mic off"), WITHOUT touching the configured armed-set — so turning it back on
restores exactly the words that were armed. Default ON (the robot listens).

This is the master switch the dashboard's Quick-controls "Listening" toggle
drives. It is deliberately distinct from the per-word arming on the Wake Words
tab: that requires at least one word to stay armed and so can't express "all
off"; this gate sits on top of that set and can silence the mic completely.
Persistent so the choice survives a reboot.

The guardian reads :func:`enabled` live each reconcile tick (~1-2s), so a
toggle applies without a restart. While listening is off the robot can still be
woken from the dashboard (the Sleep/Wake controls) — only the *voice* path is
muted.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from ..core.state_paths import persistent_path

log = logging.getLogger("listening")

# Persistent. File contents: "on" | "off". A MISSING file == ON (the default —
# the robot listens unless the operator explicitly turns the mic off).
LISTENING_FILE: Path = persistent_path("REACHY_LISTENING_FILE", "listening")


def enabled() -> bool:
    """Whether the wake-word mic is live. Default ON: a missing file (or an
    unreadable one) means on, so a transient read error never silently deafens
    the robot. Only an explicit ``off`` (or an off-synonym) disables it."""
    try:
        raw = LISTENING_FILE.read_text().strip().lower()
    except FileNotFoundError:
        return True
    except Exception:  # noqa: BLE001
        log.debug("listening enabled() read failed; defaulting on", exc_info=True)
        return True
    return raw not in ("off", "0", "false", "no")  # "on", "", anything else -> on


def set_enabled(value: bool) -> None:
    """Persist the listening toggle. Atomic write (tmp + os.replace)."""
    v = "on" if value else "off"
    LISTENING_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = LISTENING_FILE.with_suffix(LISTENING_FILE.suffix + f".tmp.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as _f:
        _f.write(v)
        _f.flush()
        os.fsync(_f.fileno())
    os.replace(tmp, LISTENING_FILE)
    log.info("listening set to %s", v)
