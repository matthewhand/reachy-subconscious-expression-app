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
import threading
import time
from dataclasses import dataclass, field
from typing import Protocol

log = logging.getLogger("motor_watchdog")


POSITION_EPS = 0.01  # radians; anything below is "no movement"
POLL_INTERVAL_S = 0.5  # check positions every 500ms
SILENT_FAIL_THRESHOLD_S = 2.5  # if commanded but no movement for this long → warn
SILENT_FAIL_WINDOW_S = 10.0    # stop looking for silent fail after this much time
                                # has passed since the command (else we keep
                                # re-warning about old commands forever).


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
            self._stop_event.wait(POLL_INTERVAL_S)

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

        # Silent-fail check: did we recently command motion but see no movement?
        with self._lock:
            last_cmd = self.state.last_play_move_ts
            last_mov = self.state.movement_detected_ts
        if last_cmd > 0 and now - last_cmd < SILENT_FAIL_WINDOW_S:
            # within the recent window
            if last_mov < last_cmd and now - last_cmd > SILENT_FAIL_THRESHOLD_S:
                # commanded ≥ threshold seconds ago, still no movement
                with self._lock:
                    self.state.silent_fail_count += 1
                    # advance last_play_move_ts to avoid re-counting the same incident
                    self.state.last_play_move_ts = 0
                log.warning(
                    "MOTOR SILENT FAIL: commanded motion %.1fs ago, "
                    "no position change detected. count=%d",
                    now - last_cmd, self.state.silent_fail_count,
                )

    def _read_head_pose(self) -> dict[str, list[float]] | None:
        """Read the head's 4x4 pose and decompose to ``{pos, quat}``.

        Best-effort and fully optional: backends/test doubles without
        ``get_current_head_pose`` (or a transient read error) simply yield
        ``None`` and the widget keeps its neutral pose. ``quat`` is
        ``[x, y, z, w]`` (scipy order) so the browser can build a THREE
        quaternion directly without re-deriving Euler order.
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
            log.debug("_read_head_pose failed", exc_info=True)
            return None
