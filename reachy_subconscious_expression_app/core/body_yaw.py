"""Keep the torso where it is during recorded moves (issue #54).

Recorded emotions / dances carry an ABSOLUTE ``body_yaw`` track (usually ~0),
and the SDK's ``play_move`` writes it every frame with no initial goto. So a
greeting played right after the wave path turned the torso to the waver — or
any micro-expression during a tracked chat — snapped the body back to centre
(the "greeting yank").

:func:`relative_to_current_yaw` wraps a Move so it plays RELATIVE to the
current torso yaw: the body track is shifted by ``current - body(0)`` and the
head pose is rotated by the same angle about the vertical axis (the head
target is in the base/world frame, so it must turn with the torso to keep the
gesture's look direction relative to the body).

Env ``REACHY_MOVES_KEEP_BODY_YAW`` (default on) — ``0`` restores the legacy
absolute playback.
"""

from __future__ import annotations

import logging
import math
import os
from typing import Any

log = logging.getLogger("body_yaw")

# Below this the wrap is skipped (no measurable yank to fix).
MIN_OFFSET_RAD = math.radians(1.0)


def enabled() -> bool:
    raw = os.environ.get("REACHY_MOVES_KEEP_BODY_YAW", "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def current_body_yaw(reachy: Any) -> float | None:
    """Live torso yaw (rad) from ``get_current_joint_positions()``; None if unknown."""
    getter = getattr(reachy, "get_current_joint_positions", None)
    if not callable(getter):
        return None
    try:
        got = getter()
        head = got[0] if isinstance(got, (tuple, list)) and got else None
        if head is None or len(head) < 1:
            return None
        val = float(head[0])
        return val if math.isfinite(val) else None
    except Exception:
        log.debug("current_body_yaw failed", exc_info=True)
        return None


def _rotz(theta: float):
    import numpy as np
    c, s = math.cos(theta), math.sin(theta)
    return np.array([[c, -s, 0.0, 0.0],
                     [s, c, 0.0, 0.0],
                     [0.0, 0.0, 1.0, 0.0],
                     [0.0, 0.0, 0.0, 1.0]], dtype=float)


class BodyYawOffsetMove:
    """Duck-typed SDK ``Move``: same clip, shifted by ``offset`` rad of yaw."""

    def __init__(self, move: Any, offset: float) -> None:
        self._move = move
        self.offset = float(offset)
        self._rz = _rotz(self.offset)

    @property
    def duration(self) -> float:
        return self._move.duration

    @property
    def sound_path(self):
        return getattr(self._move, "sound_path", None)

    def evaluate(self, t: float):
        head, antennas, body_yaw = self._move.evaluate(t)
        if head is not None:
            import numpy as np
            head = self._rz @ np.asarray(head, dtype=float)
        if body_yaw is not None:
            body_yaw = float(body_yaw) + self.offset
        return head, antennas, body_yaw

    def __getattr__(self, name: str):  # description, etc.
        return getattr(self._move, name)


def relative_to_current_yaw(move: Any, reachy: Any) -> Any:
    """Return ``move`` re-based on the live torso yaw (or ``move`` unchanged)."""
    if move is None or not enabled():
        return move
    cur = current_body_yaw(reachy)
    if cur is None:
        return move
    try:
        _h, _a, start = move.evaluate(0.0)
    except Exception:
        return move
    if start is None:
        return move
    offset = cur - float(start)
    if abs(offset) < MIN_OFFSET_RAD:
        return move
    log.info("recorded move re-based on torso yaw %.1f° (offset %+.1f°)",
             math.degrees(cur), math.degrees(offset))
    return BodyYawOffsetMove(move, offset)
