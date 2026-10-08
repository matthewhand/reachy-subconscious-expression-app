"""Sleep lock — once asleep, stay asleep until a *deliberate* wake.

Problem (live, 2026-10-06): the robot was put to sleep, a probable false
wake-word woke it, and once awake a wave started a chat. Sleep must not be
undone by ambient triggers.

Contract:

* An operator/user Sleep (WebUI Sleep / ``POST /sleep``, the control-channel
  ``sleep`` verb, ``Guardian.sleep()``'s ``manual`` default) sets a persistent
  lock (a tiny JSON file in the XDG state dir, so it survives guardian
  restarts and reboots). Issue #59: idle auto-sleep and the boot-into-sleep
  mode do NOT lock by default — a wake word wakes those. With
  ``REACHY_SLEEP_LOCK_SCOPE=all`` every sleep locks (the pre-#59 default).
* While locked the guardian logs wake-word + wave detections but does NOT
  leave SLEEPING or energise the motors. In-process schedulers (urgent
  notify, idle/statue reconcile, …) can't leave Sleep either.
* A guardian (re)start with the lock set boots straight into SLEEPING without
  spawning the motor owner.
* Only a deliberate wake clears it: the ``wake`` verb (WebUI Wake /
  ``POST /wake``), WebUI enter-guard, a *forced* simulated wake, or the
  ``sleep_unlock`` verb (clears the lock but stays asleep).

Knobs (read live, so tests and ops can flip them without a restart):

* ``REACHY_SLEEP_LOCK`` — ``on`` (default) | ``off``. Off disables the whole
  behaviour: no lock is written and an existing lock file is ignored.
* ``REACHY_SLEEP_LOCK_SCOPE`` — ``explicit`` (default, issue #59) | ``all``.
* ``REACHY_SLEEP_LOCK_PAUSE_LISTENER`` — ``off`` (default) | ``on``. On pauses
  the wake-word detectors while locked (saves CPU) instead of logging the
  ignored detections.
* ``REACHY_SLEEP_LOCK_FILE`` — full path override for the lock file.

The lock is presence-based: the file existing means locked; its JSON body
(``since`` / ``reason``) is informational. Writes are atomic (tmp +
os.replace). Every helper is best-effort and never raises into a lifecycle
transition.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any

from ..core.state_paths import persistent_path

log = logging.getLogger("sleep_lock")

ENV_ENABLED = "REACHY_SLEEP_LOCK"
ENV_SCOPE = "REACHY_SLEEP_LOCK_SCOPE"
ENV_PAUSE_LISTENER = "REACHY_SLEEP_LOCK_PAUSE_LISTENER"
ENV_FILE = "REACHY_SLEEP_LOCK_FILE"

SCOPE_ALL = "all"
SCOPE_EXPLICIT = "explicit"

_OFF_TOKENS = frozenset({"0", "off", "false", "no", "disabled"})
_ON_TOKENS = frozenset({"1", "on", "true", "yes", "enabled"})

# Sleep reasons that count as an operator/user request under the
# ``explicit`` scope. ``request:*`` = control-channel ``sleep`` verb (WebUI
# /sleep, the conversation sleep tool); ``manual`` = the Guardian.sleep()
# default. Issue #59: ``boot`` (the 'sleep'/'disabled' boot mode) is NOT a
# user lock — that boot listens for the wake word, and the wake word wakes it.
_EXPLICIT_PREFIXES = ("request", "manual", "operator", "user", "webui")


def lock_file() -> Path:
    """Resolve the lock file path at call time (env override first)."""
    return persistent_path(ENV_FILE, "sleep-lock")


def enabled() -> bool:
    """Whether the sleep-lock behaviour is on. Default ON."""
    raw = (os.environ.get(ENV_ENABLED) or "").strip().lower()
    return raw not in _OFF_TOKENS


def scope() -> str:
    """``explicit`` (default, issue #59) unless ``REACHY_SLEEP_LOCK_SCOPE=all``."""
    raw = (os.environ.get(ENV_SCOPE) or "").strip().lower()
    return SCOPE_ALL if raw == SCOPE_ALL else SCOPE_EXPLICIT


def pause_listener() -> bool:
    """Pause the wake-word detectors while locked. Default OFF (keep them
    running so ignored detections are still logged / ledgered)."""
    raw = (os.environ.get(ENV_PAUSE_LISTENER) or "").strip().lower()
    return raw in _ON_TOKENS


def should_lock_for(reason: str | None) -> bool:
    """True iff a sleep with ``reason`` should set the lock (knob + scope)."""
    if not enabled():
        return False
    if scope() == SCOPE_ALL:
        return True
    r = (reason or "manual").strip().lower()
    return r.startswith(_EXPLICIT_PREFIXES)


def is_locked() -> bool:
    """True iff the lock is set AND the behaviour is enabled. A stat failure
    reads as unlocked so a filesystem hiccup can never wedge a wake."""
    if not enabled():
        return False
    try:
        return lock_file().exists()
    except Exception:
        log.debug("sleep-lock stat failed; treating as unlocked", exc_info=True)
        return False


def read() -> dict[str, Any] | None:
    """Lock details (``locked``/``since``/``reason``) or None when unlocked.

    Ignores the enabled knob — this is the raw on-disk record (diagnostics)."""
    try:
        p = lock_file()
        if not p.exists():
            return None
        try:
            data = json.loads(p.read_text(encoding="utf-8") or "{}")
        except Exception:  # noqa: BLE001 — presence is the signal
            data = {}
        if not isinstance(data, dict):
            data = {}
        data["locked"] = True
        return data
    except Exception:  # noqa: BLE001
        return None


def lock(reason: str = "sleep") -> bool:
    """Set the lock (atomic write). Returns True iff the file was written.

    No-op (False) when the behaviour is disabled."""
    if not enabled():
        return False
    try:
        p = lock_file()
        p.parent.mkdir(parents=True, exist_ok=True)
        payload = {"locked": True, "since": time.time(), "reason": str(reason)}
        tmp = p.with_name(p.name + f".tmp.{os.getpid()}")
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, p)
        log.info("sleep lock SET (reason=%s) — only a deliberate wake will "
                 "leave Sleep", reason)
        return True
    except Exception:
        log.warning("sleep lock write failed (non-fatal)", exc_info=True)
        return False


def unlock(reason: str = "wake") -> bool:
    """Clear the lock. Returns True iff a lock file was removed. Works even
    when the knob is off, so a stale file can always be cleared."""
    try:
        p = lock_file()
        if not p.exists():
            return False
        p.unlink()
        log.info("sleep lock CLEARED (reason=%s)", reason)
        return True
    except FileNotFoundError:
        return False
    except Exception:
        log.warning("sleep lock clear failed (non-fatal)", exc_info=True)
        return False
