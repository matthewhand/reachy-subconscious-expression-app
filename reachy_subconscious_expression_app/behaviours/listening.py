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

# Saved previous /listening flag while a live conversation holds the mic.
# Presence of this file means chat currently owns the master switch.
PREV_FILE: Path = persistent_path(
    "REACHY_LISTENING_BEFORE_CHAT_FILE", "listening-before-chat")


def held_by_conversation() -> bool:
    """True while a conversation has forced /listening off."""
    try:
        return PREV_FILE.exists()
    except Exception:  # noqa: BLE001
        return False


def suspend_for_conversation() -> bool:
    """Force listening off (POST /listening enabled=false equivalent).

    Remembers the previous flag once so a second start is idempotent.
    Returns True if this call newly took the lock.
    """
    already = held_by_conversation()
    if not already:
        prev = enabled()
        PREV_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = PREV_FILE.with_suffix(PREV_FILE.suffix + f".tmp.{os.getpid()}")
        with open(tmp, "w", encoding="utf-8") as _f:
            _f.write("on" if prev else "off")
            _f.flush()
            os.fsync(_f.fileno())
        os.replace(tmp, PREV_FILE)
        log.info("listening suspended for conversation (was %s)",
                 "on" if prev else "off")
    if enabled():
        set_enabled(False)
    return not already


def restore_after_conversation() -> bool:
    """Restore the listening flag saved by :func:`suspend_for_conversation`.

    No-op if chat does not hold the lock. Returns True if a restore ran.
    """
    if not held_by_conversation():
        return False
    prev = True
    try:
        raw = PREV_FILE.read_text().strip().lower()
        prev = raw not in ("off", "0", "false", "no")
    except Exception:  # noqa: BLE001
        log.debug("listening-before-chat read failed; restoring on",
                  exc_info=True)
        prev = True
    try:
        PREV_FILE.unlink(missing_ok=True)
    except Exception:  # noqa: BLE001
        log.debug("listening-before-chat unlink failed", exc_info=True)
    set_enabled(prev)
    log.info("listening restored after conversation -> %s",
             "on" if prev else "off")
    return True
