"""Persisted motor e-stop latch (issue: sleep-locked reboot whine).

The guardian's ``_motor_estop`` (issue #54) is a sticky operator latch, but it
lived only in memory: a guardian restart or a reboot silently cleared it. This
module mirrors it to a tiny file in the same XDG state dir as the sleep lock
(docs/SLEEP_LOCK.md) so it survives restarts:

* ``kill_motors`` → :func:`latch` (file written).
* Guardian start → :func:`is_latched` restores ``_motor_estop`` and ensures
  torque is off before anything else can move.
* Only the explicit ``enable_motors`` verb → :func:`clear` (file removed).
  Wake, sleep-lock unlock and subconscious respawn never clear it.

Knobs:

* ``REACHY_ESTOP_PERSIST`` — ``on`` (default) | ``off``. Off: nothing is
  written and an existing file is ignored on boot (``clear`` still works).
* ``REACHY_ESTOP_LATCH_FILE`` — full path override for the latch file.

Presence-based like the sleep lock; writes are atomic; nothing raises.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any

from ..core.state_paths import persistent_path

log = logging.getLogger("estop_latch")

ENV_ENABLED = "REACHY_ESTOP_PERSIST"
ENV_FILE = "REACHY_ESTOP_LATCH_FILE"
_OFF_TOKENS = frozenset({"0", "off", "false", "no", "disabled"})


def latch_file() -> Path:
    return persistent_path(ENV_FILE, "motor-estop")


def enabled() -> bool:
    raw = (os.environ.get(ENV_ENABLED) or "").strip().lower()
    return raw not in _OFF_TOKENS


def is_latched() -> bool:
    """True iff the persisted latch exists AND persistence is enabled."""
    if not enabled():
        return False
    try:
        return latch_file().exists()
    except Exception:  # noqa: BLE001
        log.debug("estop latch stat failed; treating as clear", exc_info=True)
        return False


def read() -> dict[str, Any] | None:
    try:
        p = latch_file()
        if not p.exists():
            return None
        try:
            data = json.loads(p.read_text(encoding="utf-8") or "{}")
        except Exception:  # noqa: BLE001
            data = {}
        if not isinstance(data, dict):
            data = {}
        data["latched"] = True
        return data
    except Exception:  # noqa: BLE001
        return None


def latch(reason: str = "kill_motors") -> bool:
    """Persist the latch (atomic write). True iff written."""
    if not enabled():
        return False
    try:
        p = latch_file()
        p.parent.mkdir(parents=True, exist_ok=True)
        payload = {"latched": True, "since": time.time(), "reason": str(reason)}
        tmp = p.with_name(p.name + f".tmp.{os.getpid()}")
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, p)
        log.info("motor e-stop latch PERSISTED (reason=%s)", reason)
        return True
    except Exception:  # noqa: BLE001
        log.warning("motor e-stop latch write failed (non-fatal)", exc_info=True)
        return False


def clear(reason: str = "enable_motors") -> bool:
    """Remove the latch. True iff a file was removed. Works with the knob off."""
    try:
        p = latch_file()
        if not p.exists():
            return False
        p.unlink()
        log.info("motor e-stop latch CLEARED (reason=%s)", reason)
        return True
    except FileNotFoundError:
        return False
    except Exception:  # noqa: BLE001
        log.warning("motor e-stop latch clear failed (non-fatal)", exc_info=True)
        return False
