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


_OFF_TOKENS = ("off", "0", "false", "no")
VOICE_SUFFIX = ":voice"


def _read_raw() -> str | None:
    """Raw persisted value (lower-cased) or None when missing/unreadable."""
    try:
        return LISTENING_FILE.read_text().strip().lower()
    except FileNotFoundError:
        return None
    except Exception:  # noqa: BLE001
        log.debug("listening read failed; treating as unset", exc_info=True)
        return None


def _raw_is_off(raw: str | None) -> bool:
    if raw is None:
        return False
    return raw.split(":", 1)[0] in _OFF_TOKENS


def enabled() -> bool:
    """Whether the wake-word mic is live. Default ON: a missing file (or an
    unreadable one) means on, so a transient read error never silently deafens
    the robot. Only an explicit ``off`` (or ``off:voice``, or an off-synonym)
    disables it."""
    return not _raw_is_off(_read_raw())


def voice_owned_off() -> bool:
    """True iff wake words were switched off by an explicit *voice* command
    (``off:voice``). Only that kind of off survives a reboot (issue #64)."""
    raw = _read_raw()
    return _raw_is_off(raw) and raw.endswith(VOICE_SUFFIX)


def _write_raw(v: str) -> None:
    LISTENING_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = LISTENING_FILE.with_suffix(LISTENING_FILE.suffix + f".tmp.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as _f:
        _f.write(v)
        _f.flush()
        os.fsync(_f.fileno())
    os.replace(tmp, LISTENING_FILE)


def set_enabled(value: bool, *, source: str = "user") -> None:
    """Persist the listening toggle. Atomic write (tmp + os.replace).

    ``source="voice"`` marks an explicit spoken "stop listening for wake
    words" (``off:voice``): the only off that survives a reboot (issue #64).
    """
    if value:
        v = "on"
    else:
        v = "off" + (VOICE_SUFFIX if source == "voice" else "")
    _write_raw(v)
    log.info("listening set to %s", v)


def set_persistent(value: bool, *, source: str = "voice") -> str:
    """Set the *lasting* wake-word listening preference (issue #65).

    While a chat holds the master switch (it forces the live value off and
    remembers the previous one), writing the live file would be undone when the
    chat ends — so the change goes to the remembered value instead. Returns
    ``"live"`` or ``"after_chat"``."""
    if held_by_conversation():
        v = "on" if value else ("off" + (VOICE_SUFFIX if source == "voice" else ""))
        tmp = PREV_FILE.with_suffix(PREV_FILE.suffix + f".tmp.{os.getpid()}")
        with open(tmp, "w", encoding="utf-8") as _f:
            _f.write(v)
            _f.flush()
            os.fsync(_f.fileno())
        os.replace(tmp, PREV_FILE)
        log.info("listening preference set to %s (applies when the chat ends)", v)
        return "after_chat"
    set_enabled(value, source=source)
    return "live"


def reset_on_boot() -> bool:
    """Boot policy (issue #64): wake words are armed by default at every boot.

    A persisted ``off`` that is NOT voice-owned (a stale dashboard toggle, a
    crashed chat's hold, a test run) is reset to ``on`` and logged. A
    voice-owned off stays. Returns True iff the value was reset."""
    raw = _read_raw()
    if _raw_is_off(raw) and not raw.endswith(VOICE_SUFFIX):
        log.warning("listening: persisted %r from a previous run reset to on "
                    "at boot (wake words are armed by default; only a voice "
                    "command keeps them off across a reboot)", raw)
        try:
            _write_raw("on")
        except Exception:  # noqa: BLE001
            log.warning("listening boot reset failed", exc_info=True)
            return False
        return True
    return False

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
        prev_raw = _read_raw() if not prev else "on"
        PREV_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = PREV_FILE.with_suffix(PREV_FILE.suffix + f".tmp.{os.getpid()}")
        with open(tmp, "w", encoding="utf-8") as _f:
            _f.write(prev_raw if not prev and prev_raw else "on")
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
    raw = "on"
    try:
        raw = PREV_FILE.read_text().strip().lower()
        prev = not _raw_is_off(raw)
    except Exception:  # noqa: BLE001
        log.debug("listening-before-chat read failed; restoring on",
                  exc_info=True)
        prev = True
    try:
        PREV_FILE.unlink(missing_ok=True)
    except Exception:  # noqa: BLE001
        log.debug("listening-before-chat unlink failed", exc_info=True)
    if prev:
        set_enabled(True)
    else:
        set_enabled(False, source="voice" if raw.endswith(VOICE_SUFFIX) else "user")
    log.info("listening restored after conversation -> %s",
             "on" if prev else "off")
    return True
