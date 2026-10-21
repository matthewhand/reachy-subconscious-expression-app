"""Motor watchdog — read-only thread that confirms motors actually move.

Runs INSIDE the subconscious service, sharing its ReachyMini handle. The
watchdog never sends motor commands; it only reads `get_current_joint_positions`
and reports:

  - movement_detected_ts: last time positions changed beyond a threshold
  - last_play_move_ts:    last time the executor commanded a play_move
  - silent_fail_count:    play_moves that elapsed without any movement

If a commanded play_move is followed by silence (no position change within
T_silent_fail), we log a WARNING. Operator can see this in the WebUI / logs.

Defense in depth: even if motor_lock + Conflicts= work, if motors are
unenergized or the daemon is in a degraded state, our subconscious would
issue play_moves into the void. The watchdog catches this.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Protocol

log = logging.getLogger("motor_watchdog")


POSITION_EPS = 0.01  # radians; anything below is "no movement"
# Joint publish rate for Puppet 3D (/ws/joints). Default 10 Hz (was 2 Hz).
# Env override for slow boxes: REACHY_MOTOR_WATCHDOG_POLL_S=0.5
def _poll_interval_s() -> float:
    raw = os.environ.get("REACHY_MOTOR_WATCHDOG_POLL_S", "0.1")
    try:
        v = float(raw)
    except (TypeError, ValueError):
        v = 0.1
    return max(0.05, min(2.0, v))


_CHAT_STATES = frozenset({"LISTENING", "THINKING", "SPEAKING", "MUTED"})


def _guardian_chat_state() -> str:
    """Guardian operating state, or '' when the contract is unreadable."""
    try:
        from ..core.live_contracts import read_guardian_state
        snap = read_guardian_state() or {}
        return str(snap.get("state") or "").upper()
    except Exception:
        return ""


POLL_INTERVAL_S = _poll_interval_s()
# Issue #111 — slower position reads while torque is off so we consume the
# daemon joint stream less often (the daemon itself stays at 50 Hz).
POLL_RESTING_S = max(0.5, POLL_INTERVAL_S * 5.0)
SILENT_FAIL_THRESHOLD_S = 2.5  # if commanded but no movement for this long → warn
SILENT_FAIL_WINDOW_S = 10.0    # stop looking for silent fail after this much time
                                # has passed since the command (else we keep
                                # re-warning about old commands forever).

# M84 head_pose fallback: when the SDK's 4x4 getter is unavailable on this
# deployment, read the head pose as euler {x,y,z,roll,pitch,yaw} straight off
# the daemon's HTTP state endpoint. Localhost — the watchdog runs on the same
# Pi as the daemon. Short timeout: this is on the joint-poll path and must
# never stall the loop. Env-overridable so tests can point elsewhere / disable.
# HTTP fallback is rate-limited (see MotorWatchdog) so 10 Hz joint polls do
# not hammer the daemon when the SDK pose path is unavailable.
DAEMON_STATE_URL = os.environ.get(
    "REACHY_DAEMON_STATE_URL", "http://localhost:8000/api/state/full"
)
DAEMON_STATE_TIMEOUT_S = 0.4
HTTP_POSE_MIN_INTERVAL_S = 0.25


class ReachyLike(Protocol):
    def get_current_joint_positions(self) -> tuple[list[float], list[float]]: ...

    # Optional: 4x4 head pose. The watchdog probes for it defensively so test
    # doubles and degraded backends that lack it simply skip pose publishing.
    def get_current_head_pose(self): ...  # -> np.ndarray (4x4)


@dataclass
class WatchdogState:
    last_positions: list[float] | None = None
    movement_detected_ts: float = 0.0
    last_play_move_ts: float = 0.0
    silent_fail_count: int = 0
    polls: int = 0
    samples_with_motion: int = 0


class MotorWatchdog:
    """Background thread, started by the subconscious service."""

    def __init__(self, reachy: ReachyLike) -> None:
        self.reachy = reachy
        self.state = WatchdogState()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        # Used by the executor to tell us "I just commanded motion".
        self._lock = threading.Lock()
        self._http_pose_cache: dict | None = None
        self._http_pose_ts: float = 0.0
        self._motors_resting = False
        self._chat_state = ""
        self._chat_state_ts = 0.0

    def set_motors_resting(self, resting: bool) -> None:
        """Slow (or restore) joint polling when torque is off (issue #111)."""
        self._motors_resting = bool(resting)

    def poll_interval_s(self) -> float:
        return POLL_RESTING_S if self._motors_resting else POLL_INTERVAL_S

    def _cached_chat_state(self, now: float) -> str:
        """Guardian chat state, reused for one poll interval (issue #149)."""
        if self._chat_state_ts > 0 and (now - self._chat_state_ts) < self.poll_interval_s():
            return self._chat_state
        self._chat_state = _guardian_chat_state()
        self._chat_state_ts = now
        return self._chat_state

    # ---- lifecycle -------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._loop, name="motor-watchdog", daemon=True,
        )
        self._thread.start()
        log.info("watchdog started (poll=%.1fs eps=%.3frad)",
                 POLL_INTERVAL_S, POSITION_EPS)

    def stop(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=timeout)
        self._thread = None

    # ---- public API ------------------------------------------------------

    def note_play_move_commanded(self) -> None:
        """Executor calls this just before/after a play_move()."""
        with self._lock:
            self.state.last_play_move_ts = time.monotonic()

    def snapshot(self) -> dict:
        with self._lock:
            s = self.state
            return {
                "polls": s.polls,
                "samples_with_motion": s.samples_with_motion,
                "silent_fail_count": s.silent_fail_count,
                "movement_detected_age_s": (
                    None if s.movement_detected_ts == 0
                    else round(time.monotonic() - s.movement_detected_ts, 2)
                ),
                "last_play_move_age_s": (
                    None if s.last_play_move_ts == 0
                    else round(time.monotonic() - s.last_play_move_ts, 2)
                ),
            }

    # ---- internal --------------------------------------------------------

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._tick()
            except Exception:
                log.exception("watchdog tick crashed; continuing")
            self._stop_event.wait(self.poll_interval_s())

    def _tick(self) -> None:
        try:
            head, antennas = self.reachy.get_current_joint_positions()
        except Exception:
            log.exception("get_current_joint_positions failed")
            return
        positions = list(head) + list(antennas)
        now = time.monotonic()

        # M41 — publish live joints to the WebUI's 3D widget. Best-effort;
        # never let a file-IO hiccup crash the watchdog.
        #
        # We also publish the head's 4x4 pose decomposed to pos+quat. The 3D
        # widget poses the head link directly from it: this host's daemon runs
        # AnalyticalKinematics and never emits the Stewart passive joints that
        # the raw leg angles would need to actually move the head plate.
        head_pose = self._read_head_pose()
        try:
            from reachy_subconscious_expression_app.subconscious.motor_state import (
                write_joint_positions,
            )
            write_joint_positions(list(head), list(antennas), head_pose=head_pose)
        except Exception:
            log.debug("write_joint_positions failed", exc_info=True)

        with self._lock:
            self.state.polls += 1
            prev = self.state.last_positions
            self.state.last_positions = positions

        moved = False
        if prev is not None and len(prev) == len(positions):
            delta = max(abs(a - b) for a, b in zip(prev, positions))
            moved = delta > POSITION_EPS

        if moved:
            with self._lock:
                self.state.movement_detected_ts = now
                self.state.samples_with_motion += 1
            return

        # Chat holds motors on purpose (listen / think / speak). A still
        # pose there is not a silent fail (issue #149).
        if self._cached_chat_state(now) in _CHAT_STATES:
            return

        # Silent-fail check: did we recently command motion but see no movement?
        # Do read -> decide -> reset under a SINGLE lock acquisition: across a
        # released-and-reacquired lock, a concurrent note_play_move_commanded()
        # (executor thread) could set a fresh last_play_move_ts that we'd then
        # clobber back to 0, dropping silent-fail detection for that new command.
        # Reset only if the ts is unchanged (identity compare); capture the count
        # under the lock and log OUTSIDE it.
        warn = None
        with self._lock:
            last_cmd = self.state.last_play_move_ts
            last_mov = self.state.movement_detected_ts
            if (last_cmd > 0 and now - last_cmd < SILENT_FAIL_WINDOW_S
                    and last_mov < last_cmd
                    and now - last_cmd > SILENT_FAIL_THRESHOLD_S):
                self.state.silent_fail_count += 1
                count = self.state.silent_fail_count
                # Clear only if no NEWER command landed since we read last_cmd,
                # so we don't drop detection for a freshly-commanded motion.
                if self.state.last_play_move_ts == last_cmd:
                    self.state.last_play_move_ts = 0
                warn = (now - last_cmd, count)
        if warn is not None:
            log.warning(
                "MOTOR SILENT FAIL: commanded motion %.1fs ago, "
                "no position change detected. count=%d",
                warn[0], warn[1],
            )

    def _read_head_pose(self) -> dict[str, list[float]] | None:
        """Read the head pose and decompose to ``{pos, quat}``.

        Two sources, tried in order, both best-effort and fully optional:

        1. The SDK's 4x4 getter ``get_current_head_pose()`` — the ideal source.
        2. The daemon's HTTP ``/api/state/full`` euler pose, as a *fallback*.

        Why the fallback exists (the M84 live break, 2026-06-05): on this
        deployment the SDK getter is fed by a WebSocket ``head_pose`` stream
        that wasn't reaching the watchdog — the underlying client asserts
        ``_last_head_pose is not None`` and raises when no pose frame has
        arrived, so this method silently yielded ``None`` and the head_pose was
        never written even though the daemon *did* know the pose (it serves it
        as euler ``{x,y,z,roll,pitch,yaw}`` over HTTP). Deriving pos+quat from
        that euler keeps the 3D widget's head live regardless of the WS stream.

        Backends/test doubles with neither source simply yield ``None`` and the
        widget keeps its neutral pose. ``quat`` is ``[x, y, z, w]`` (scipy
        order) so the browser builds a THREE quaternion directly without
        re-deriving Euler order.
        """
        hp = self._head_pose_from_sdk()
        if hp is not None:
            return hp
        return self._head_pose_from_daemon_euler()

    def _head_pose_from_sdk(self) -> dict[str, list[float]] | None:
        """Decompose the SDK's 4x4 head-pose getter to ``{pos, quat}``.

        Returns ``None`` when the getter is absent, raises, or yields anything
        that is not a 4x4 (e.g. the client raised "No head pose received yet").
        """
        getter = getattr(self.reachy, "get_current_head_pose", None)
        if getter is None:
            return None
        try:
            import numpy as np
            from scipy.spatial.transform import Rotation as R

            m = np.asarray(getter(), dtype=float)
            if m.shape != (4, 4):
                return None
            pos = [float(v) for v in m[:3, 3]]
            quat = [float(v) for v in R.from_matrix(m[:3, :3]).as_quat()]
            return {"pos": pos, "quat": quat}
        except Exception:
            log.debug("_head_pose_from_sdk failed", exc_info=True)
            return None

    def _head_pose_from_daemon_euler(self) -> dict[str, list[float]] | None:
        """Fallback: derive ``{pos, quat}`` from the daemon's euler head pose.

        Hits ``GET /api/state/full`` on the local daemon and converts its
        ``head_pose: {x,y,z,roll,pitch,yaw}`` into the same pos+quat the widget
        expects. Best-effort: any failure (daemon down, network, missing/garbled
        field) yields ``None``. Short timeout so it never stalls the poll loop.
        Cached for ``HTTP_POSE_MIN_INTERVAL_S`` so a 10 Hz joint poll does not
        open a new HTTP request every tick when the SDK pose path is down.
        """
        now = time.monotonic()
        if (
            self._http_pose_cache is not None
            and (now - self._http_pose_ts) < HTTP_POSE_MIN_INTERVAL_S
        ):
            return self._http_pose_cache
        try:
            import requests

            rsp = requests.get(DAEMON_STATE_URL, timeout=DAEMON_STATE_TIMEOUT_S)
            rsp.raise_for_status()
            euler = rsp.json().get("head_pose")
            pose = _euler_head_pose_to_pos_quat(euler)
            self._http_pose_cache = pose
            self._http_pose_ts = now
            return pose
        except Exception:
            log.debug("_head_pose_from_daemon_euler failed", exc_info=True)
            # Keep last good pose briefly rather than clearing every failure.
            self._http_pose_ts = now
            return self._http_pose_cache


def _euler_head_pose_to_pos_quat(euler: object) -> dict[str, list[float]] | None:
    """Convert a daemon euler head pose to ``{pos, quat}``.

    ``euler`` is the daemon's ``{x, y, z, roll, pitch, yaw}`` dict (translation
    in metres, rotation in radians). Returns ``{"pos": [x,y,z], "quat":
    [x,y,z,w]}`` with the quaternion in scipy/THREE order, or ``None`` if the
    input isn't a usable mapping of those six floats.

    The rotation uses intrinsic ``xyz`` euler (roll→pitch→yaw), matching the
    daemon's convention and round-tripping its own quaternion.
    """
    if not isinstance(euler, dict):
        return None
    try:
        from scipy.spatial.transform import Rotation as R

        pos = [float(euler["x"]), float(euler["y"]), float(euler["z"])]
        rpy = [float(euler["roll"]), float(euler["pitch"]), float(euler["yaw"])]
        quat = [float(v) for v in R.from_euler("xyz", rpy).as_quat()]
        return {"pos": pos, "quat": quat}
    except (KeyError, TypeError, ValueError):
        log.debug("_euler_head_pose_to_pos_quat: bad input %r", euler, exc_info=True)
        return None
