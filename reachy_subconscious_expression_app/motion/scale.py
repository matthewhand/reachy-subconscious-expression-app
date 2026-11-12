"""Scale a recorded clip around rest: ``rest + intensity * (frame - clip_start)``.

Antenna scale is independent so ambient / micro-expression sources can hold
antennas still (issue #77) while the head still nods a fraction of the clip.
"""

from __future__ import annotations

import math
from typing import Any, Optional

import numpy as np

# tool_call / reaction are operator- or conversation-requested gestures.
# ambient (idle, expression-LLM, micro-expression) is not.
EXPLICIT_SOURCES = frozenset({"tool_call", "reaction"})
MICRO_HEAD_PRIMITIVE = "micro_head"


def scale_scalar(
    frame: float | None,
    *,
    start: float | None,
    rest: float | None,
    intensity: float,
) -> float | None:
    if frame is None:
        return None
    k = float(intensity)
    s0 = float(start) if start is not None else float(frame)
    r0 = float(rest) if rest is not None else 0.0
    return r0 + k * (float(frame) - s0)


def yaw_pitch_deg(head: Any) -> tuple[float, float]:
    """Extract yaw/pitch degrees from a 4x4 ``Rz(yaw) @ Ry(pitch)`` pose."""
    t = np.asarray(head, dtype=float)
    yaw = math.degrees(math.atan2(float(t[1, 0]), float(t[0, 0])))
    pitch = math.degrees(math.asin(max(-1.0, min(1.0, -float(t[2, 0])))))
    return yaw, pitch


def head_pose(yaw_deg: float, pitch_deg: float = 0.0) -> np.ndarray:
    """Build a 4x4 ``Rz(yaw) @ Ry(pitch)`` (SDK ``create_head_pose`` convention)."""
    y = math.radians(float(yaw_deg))
    p = math.radians(float(pitch_deg))
    cy, sy = math.cos(y), math.sin(y)
    cp, sp = math.cos(p), math.sin(p)
    t = np.eye(4)
    t[0, 0], t[0, 1], t[0, 2] = cy * cp, -sy, cy * sp
    t[1, 0], t[1, 1], t[1, 2] = sy * cp, cy, sy * sp
    t[2, 0], t[2, 1], t[2, 2] = -sp, 0.0, cp
    return t


def scale_head(
    frame: Any,
    *,
    start: Any,
    rest: Any,
    intensity: float,
) -> Any:
    if frame is None:
        return None
    fy, fp = yaw_pitch_deg(frame)
    sy, sp = yaw_pitch_deg(start) if start is not None else (fy, fp)
    ry, rp = yaw_pitch_deg(rest) if rest is not None else (0.0, 0.0)
    k = float(intensity)
    out = head_pose(ry + k * (fy - sy), rp + k * (fp - sp))
    # Keep XYZ translation on the same formula so a clip that leans still leans.
    try:
        ft = np.asarray(frame, dtype=float)[:3, 3]
        st = (np.asarray(start, dtype=float)[:3, 3]
              if start is not None else ft)
        rt = (np.asarray(rest, dtype=float)[:3, 3]
              if rest is not None else np.zeros(3))
        out[:3, 3] = rt + k * (ft - st)
    except Exception:
        pass
    return out


def scale_vec(
    frame: Any,
    *,
    start: Any,
    rest: Any,
    intensity: float,
) -> Any:
    if frame is None:
        return None
    k = float(intensity)
    if abs(k) < 1e-12:
        # Omit the group — re-sending rest every play_move frame is a
        # periodic write. The servo already holds; chat uses one
        # ChatAntennaHold pose write instead.
        return None
    f = np.asarray(frame, dtype=float)
    s = np.asarray(start if start is not None else frame, dtype=float)
    r = np.asarray(rest if rest is not None else np.zeros_like(f), dtype=float)
    return r + k * (f - s)


def is_explicit_gesture(desire: Any) -> bool:
    prims = list(getattr(desire, "primitives", None) or [])
    if MICRO_HEAD_PRIMITIVE in prims:
        return False
    return getattr(desire, "source", None) in EXPLICIT_SOURCES


def antenna_scale_for(desire: Any) -> float:
    """Antenna intensity: 0 for ambient / micro-expression; else desire intensity.

    Dance antenna ``wiggle`` (opposing oscillation) is therefore blocked unless
    the desire is an explicit gesture (tool_call / reaction).
    """
    if not is_explicit_gesture(desire):
        return 0.0
    try:
        return float(getattr(desire, "intensity", 1.0) or 0.0)
    except (TypeError, ValueError):
        return 0.0


# Operator / explicit primitives that goto_target antennas outside play_move.
_ANTENNA_GOTO_PRIMITIVES = frozenset({"stand_up_straight", "nudge_pose"})
_HEAD_ONLY_PRIMITIVES = frozenset({MICRO_HEAD_PRIMITIVE, "think_head"})


def desire_commands_antennas(desire: Any) -> bool:
    """True when executing ``desire`` will write antenna targets.

    Head-only paths (micro_head, think_head, ambient clips at scale 0) do
    not. After a True result during chat, ChatAntennaHold may issue one
    restore write.
    """
    prims = list(getattr(desire, "primitives", None) or [])
    if prims and all(p in _HEAD_ONLY_PRIMITIVES for p in prims):
        return False
    if any(p in _ANTENNA_GOTO_PRIMITIVES for p in prims):
        return True
    try:
        return float(antenna_scale_for(desire) or 0.0) > 0.0
    except (TypeError, ValueError):
        return False


def rest_from_reachy(reachy: Any) -> tuple[Any, Any, float]:
    """Best-effort current pose used as the scale origin.

    Head falls back to identity (the fake / tests start there; production
    playback still eases to the first scaled frame over >=0.3 s).
    """
    head = np.eye(4)
    ants = np.array([0.0, 0.0])
    body = 0.0
    getter = getattr(reachy, "get_current_joint_positions", None)
    if not callable(getter):
        return head, ants, body
    try:
        got = getter()
        if isinstance(got, (tuple, list)) and got:
            h = got[0]
            if isinstance(h, (tuple, list)) and h:
                body = float(h[0])
            if len(got) >= 2 and isinstance(got[1], (tuple, list)) and len(got[1]) >= 2:
                ants = np.array([float(got[1][0]), float(got[1][1])], dtype=float)
    except Exception:
        pass
    return head, ants, body
