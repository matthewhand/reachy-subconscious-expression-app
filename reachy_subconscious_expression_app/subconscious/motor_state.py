"""Motor-controller state contract (M36).

A tiny file-backed pub/sub between the subconscious-body service and the
WebUI. The writer (motion_executor + service) atomically rewrites a JSON
blob at every interesting transition; the reader (signals_snapshot) does
a best-effort read on every WS tick.

Why a file, not a socket / shared queue:
- The subconscious service and the WebUI run in separate processes
  (separate systemd units). A file lives across restarts of either side.
- Atomic write via os.replace() makes torn reads impossible.
- Single small struct keeps reader/writer trivially correct.

Schema (all keys present; nullable where noted):
    {
        "ts":                 float  - monotonic-clock-ish wall ts of write
        "current_primitive":  str | None  - primitive name now playing, else null
        "kind":               str | None  - "dance" | "emotion" | null
        "started_at":         float | None  - wall-clock ts.monotonic() at play start
        "duration_s":         float | None  - estimated play duration
        "motors_at_rest":     bool   - whether motors are de-energized
        "queue_depth":        int    - desires waiting after current
        "completed_count":    int    - lifetime counter, bumps after each finish
        "last_completed_at":  float | None - wall ts when last primitive finished
        "pid":                int | None - writer process id (issue #54)
        "boot_id":            str | None - kernel boot id of the write (issue #54)
    }

Staleness (issue #54): the file lives in /tmp and outlives the writer, so a
record left by a previous guardian process (or a previous boot) must not be
read as the live torque state. ``read_state(same_process=True)`` returns None
for any record not written by THIS process in THIS boot; readers inside the
folded guardian (boot waits, the conv awake-posture wait) use it.

Best-effort writes — failures are swallowed; nothing here should ever crash
a motion execution path.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Any

from ..core.ephemeral_paths import default_for, path_for

log = logging.getLogger("motor_state")


# Default contract path. Override via REACHY_MOTOR_STATE_FILE env (used by tests).
DEFAULT_STATE_FILE = default_for("motor_state")


def state_file() -> Path:
    """Resolve the active state-file path. Env-overridable for tests."""
    return path_for("motor_state")


def _empty_state() -> dict[str, Any]:
    return {
        "ts": 0.0,
        "current_primitive": None,
        "kind": None,
        "started_at": None,
        "duration_s": None,
        "motors_at_rest": True,
        "queue_depth": 0,
        "completed_count": 0,
        "last_completed_at": None,
        "pid": None,
        "boot_id": None,
    }


def _boot_id() -> str | None:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip() or None
    except OSError:
        return None


_BOOT_ID = _boot_id()


def is_stale(state: dict[str, Any] | None, *, same_process: bool = True) -> bool:
    """True when ``state`` cannot describe this process's live motors.

    A record from another boot is always stale. With ``same_process`` (the
    default) a record from another PID — e.g. a guardian that crashed and was
    restarted — is stale too. Legacy records without pid/boot_id are stale.
    """
    if not isinstance(state, dict):
        return True
    bid = state.get("boot_id")
    if _BOOT_ID is not None and bid != _BOOT_ID:
        return True
    if same_process and state.get("pid") != os.getpid():
        return True
    return False


def read_state(
    path: Path | None = None, *, same_process: bool = False,
) -> dict[str, Any] | None:
    """Best-effort read. Returns None on missing or corrupt file.

    ``same_process=True`` also returns None for a stale record (see
    :func:`is_stale`) so a leftover file never reads as the live state.
    """
    p = path or state_file()
    try:
        if not p.exists():
            return None
        data = json.loads(p.read_text())
        if not isinstance(data, dict):
            return None
        # Backfill any missing fields against the schema so callers always
        # see a uniform shape — but only if we got something resembling our
        # schema.
        base = _empty_state()
        base.update({k: v for k, v in data.items() if k in base})
        if same_process and is_stale(base, same_process=True):
            return None
        return base
    except (OSError, ValueError, json.JSONDecodeError):
        log.debug("read_state: failed for %s", p, exc_info=True)
        return None


def _atomic_write(path: Path, payload: dict[str, Any]) -> None:
    """os.replace() guarantees readers never see a partial file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        prefix=".motor-state.", suffix=".tmp", dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(payload, f)
        os.replace(tmp, path)
    except Exception:
        # Clean up the tempfile if replace failed.
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# In-process counter so each write of a completion bumps it. Reset to whatever
# the file said on first read.
_runtime_counter: dict[str, int] = {"n": -1}


def _ensure_counter_seeded(path: Path) -> int:
    if _runtime_counter["n"] >= 0:
        return _runtime_counter["n"]
    existing = read_state(path)
    if existing and isinstance(existing.get("completed_count"), int):
        _runtime_counter["n"] = existing["completed_count"]
    else:
        _runtime_counter["n"] = 0
    return _runtime_counter["n"]


def write_state(payload: dict[str, Any], path: Path | None = None) -> bool:
    """Best-effort write. Returns True on success, False on any failure.

    Caller passes a partial dict; missing keys are filled with the empty
    schema defaults so the on-disk file is always complete.
    """
    p = path or state_file()
    try:
        base = _empty_state()
        base.update(payload)
        base["ts"] = time.time()
        base["pid"] = os.getpid()
        base["boot_id"] = _BOOT_ID
        _atomic_write(p, base)
        return True
    except Exception:
        log.debug("write_state: failed for %s", p, exc_info=True)
        return False


def write_motor_wake(*, queue_depth: int = 0, path: Path | None = None) -> bool:
    """Called when motors wake up (energize + wake_up gesture)."""
    return write_state({
        "motors_at_rest": False,
        "current_primitive": None,
        "queue_depth": queue_depth,
    }, path=path)


def write_primitive_start(
    name: str,
    *,
    kind: str,
    duration_s: float,
    queue_depth: int = 0,
    path: Path | None = None,
) -> bool:
    """Called the instant before play_move() fires."""
    p = path or state_file()
    _ensure_counter_seeded(p)
    return write_state({
        "current_primitive": name,
        "kind": kind,
        "started_at": time.monotonic(),
        "duration_s": duration_s,
        "motors_at_rest": False,
        "queue_depth": queue_depth,
        "completed_count": _runtime_counter["n"],
    }, path=p)


def write_primitive_done(
    *,
    queue_depth: int = 0,
    path: Path | None = None,
) -> bool:
    """Called after play_move() returns (+ any post-motion TTS play)."""
    p = path or state_file()
    n = _ensure_counter_seeded(p) + 1
    _runtime_counter["n"] = n
    return write_state({
        "current_primitive": None,
        "kind": None,
        "started_at": None,
        "duration_s": None,
        "motors_at_rest": False,
        "queue_depth": queue_depth,
        "completed_count": n,
        "last_completed_at": time.time(),
    }, path=p)


def write_motors_resting(*, path: Path | None = None) -> bool:
    """Called when motors disengage (M6.5 auto-sleep)."""
    return write_state({
        "current_primitive": None,
        "kind": None,
        "started_at": None,
        "duration_s": None,
        "motors_at_rest": True,
        "queue_depth": 0,
    }, path=path)


# ---------- M41: joint-position pub/sub for the 3D widget -----------------
#
# The Signals tab renders a live 3D Reachy Mini and needs current joint
# positions (head 6 or 7 floats + antennas 2 floats). The motor watchdog
# already polls these every 500 ms inside the subconscious-body service;
# this helper lets it publish them to the WebUI without coupling the two
# processes. Same file-backed atomic-write pattern as the motor-controller
# state above. Best-effort: WebUI gracefully shows the neutral pose when
# the file is absent (watchdog not running, motor service off, etc.).

DEFAULT_JOINTS_FILE = default_for("joint_positions")


def joints_file() -> Path:
    """Resolve the active joint-positions file path. Env-overridable for tests."""
    return path_for("joint_positions")


def write_joint_positions(
    head: list[float],
    antennas: list[float],
    *,
    head_pose: dict[str, list[float]] | None = None,
    path: Path | None = None,
) -> bool:
    """Best-effort write of the live joint state. Returns True on success.

    ``head_pose`` (optional) carries the head's 4x4 pose decomposed to
    ``{"pos": [x, y, z], "quat": [x, y, z, w]}``. The 3D widget poses the head
    link directly from this because the host daemon runs AnalyticalKinematics
    and never emits the Stewart passive-joint solution that the leg angles would
    otherwise need to move the head plate. Absent → widget keeps neutral pose.
    """
    p = path or joints_file()
    try:
        payload: dict[str, Any] = {
            "ts": time.time(),
            "head": [float(x) for x in head],
            "antennas": [float(x) for x in antennas],
        }
        if head_pose is not None:
            pos = head_pose.get("pos")
            quat = head_pose.get("quat")
            if isinstance(pos, (list, tuple)) and isinstance(quat, (list, tuple)):
                payload["head_pose"] = {
                    "pos": [float(x) for x in pos],
                    "quat": [float(x) for x in quat],
                }
        _atomic_write(p, payload)
        return True
    except Exception:
        log.debug("write_joint_positions: failed for %s", p, exc_info=True)
        return False


def read_joint_positions(path: Path | None = None) -> dict[str, Any] | None:
    """Best-effort read. Returns None on missing or corrupt file."""
    p = path or joints_file()
    try:
        if not p.exists():
            return None
        data = json.loads(p.read_text())
        if not isinstance(data, dict):
            return None
        head = data.get("head")
        antennas = data.get("antennas")
        if not isinstance(head, list) or not isinstance(antennas, list):
            return None
        out: dict[str, Any] = {
            "ts": data.get("ts"),
            "head": [float(x) for x in head],
            "antennas": [float(x) for x in antennas],
        }
        hp = data.get("head_pose")
        if isinstance(hp, dict):
            pos = hp.get("pos")
            quat = hp.get("quat")
            if isinstance(pos, list) and isinstance(quat, list):
                out["head_pose"] = {
                    "pos": [float(x) for x in pos],
                    "quat": [float(x) for x in quat],
                }
        return out
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        log.debug("read_joint_positions: failed for %s", p, exc_info=True)
        return None
