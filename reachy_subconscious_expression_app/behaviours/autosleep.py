"""Operator-configurable auto-sleep — DEFAULT OFF.

The robot used to disengage its motors after a short idle window (and the
guardian put the whole system to sleep after a longer one). That kept it
power-thrifty but meant it constantly nodded off — and, on this unit, snapped
awake roughly. Per the operator's request, auto-sleep is now **off by default**:
the robot stays energized on idle until you turn auto-sleep on (and pick the
idle timeout) from the dashboard. It can always still be put to sleep
explicitly (the "go to sleep" voice tool / the WebUI sleep button / a sleep
wake-word) — this only governs the *automatic, idle-triggered* nap.

One persistent config (survives reboot) governs BOTH idle-sleep paths:
  * the subconscious motor auto-sleep (rest motors after ``idle_s``), and
  * the guardian inactivity-timer lifecycle sleep,
both of which gate on :func:`enabled`.

The subconscious reads this every idle motor-loop tick, so the file is kept
tiny and read directly (the OS page-caches it; a steady idle re-reads from
RAM). The WebUI writes it; the subconscious (a separate process) picks the
change up on its next read.

Env override of the file path: ``REACHY_AUTOSLEEP_FILE``.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from ..core.state_paths import persistent_path

log = logging.getLogger("autosleep")

# DEFAULT OFF — the robot stays awake/energized on idle unless turned on.
DEFAULT_ENABLED = False
# Idle seconds before the motor auto-sleep fires (when enabled). Matches the
# historical M6.5 default so turning auto-sleep on reproduces the old timing.
DEFAULT_IDLE_S = 15.0

AUTOSLEEP_FILE: Path = persistent_path("REACHY_AUTOSLEEP_FILE", "autosleep-config")


def _read() -> tuple[bool, float]:
    """(enabled, idle_s) from the persistent file, or the defaults.

    Any malformed/missing file reads back as the defaults (auto-sleep OFF) so a
    corrupt config can never wedge the robot into a sleep loop."""
    try:
        d = json.loads(AUTOSLEEP_FILE.read_text())
        enabled = bool(d["enabled"])
        idle = float(d["idle_s"])
    except (FileNotFoundError, OSError, ValueError, TypeError, KeyError):
        return DEFAULT_ENABLED, DEFAULT_IDLE_S
    if idle <= 0:
        idle = DEFAULT_IDLE_S
    return enabled, idle


def config() -> tuple[bool, float]:
    """Return ``(enabled, idle_s)``. Cheap — read once per idle tick."""
    return _read()


def enabled() -> bool:
    """Whether idle auto-sleep is on (default False)."""
    return _read()[0]


def idle_s() -> float:
    """Idle seconds before the motor auto-sleep fires (default 15)."""
    return _read()[1]


def set_config(*, enabled: bool | None = None, idle_s: float | None = None) -> bool:
    """Persist the auto-sleep config (atomic). Returns success.

    Omitted keys keep their current persisted value. ``idle_s`` must be > 0.
    A bad request is rejected (False), leaving the prior file untouched. The
    subconscious + guardian pick the change up on their next read.
    """
    cur_enabled, cur_idle = _read()
    try:
        en = bool(enabled) if enabled is not None else cur_enabled
        idle = float(idle_s) if idle_s is not None else cur_idle
    except (TypeError, ValueError):
        return False
    if idle <= 0:
        return False
    p = AUTOSLEEP_FILE
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + f".tmp.{os.getpid()}")
        with open(tmp, "w", encoding="utf-8") as _f:
            _f.write(json.dumps({"enabled": en, "idle_s": idle}))
            _f.flush()
            os.fsync(_f.fileno())
        os.replace(tmp, p)
        log.info("auto-sleep config set: enabled=%s idle_s=%s", en, idle)
        return True
    except OSError:
        log.warning("auto-sleep set_config write to %s failed", p, exc_info=True)
        return False
