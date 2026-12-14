"""Motion limit clamping per the Reachy Mini SDK.

Pulled from the platform analysis article:
- body_yaw         : [-180°, 180°]
- head_pitch/roll  : [-40°, 40°]
- combined         : |body_yaw - head_yaw| ≤ 65° (cable strain)
- head_yaw         : [-65°, 65°] effectively (so combined holds with body_yaw=0)

Functions accept degrees and return degrees (and a list of clamp events).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

log = logging.getLogger("sdk_limits")


BODY_YAW_MIN, BODY_YAW_MAX = -180.0, 180.0
HEAD_YAW_MIN, HEAD_YAW_MAX = -65.0, 65.0
HEAD_PITCH_MIN, HEAD_PITCH_MAX = -40.0, 40.0
HEAD_ROLL_MIN, HEAD_ROLL_MAX = -40.0, 40.0
BODY_HEAD_YAW_DELTA_MAX = 65.0


@dataclass
class ClampResult:
    body_yaw: float
    head_yaw: float
    head_pitch: float
    head_roll: float
    clamped: list[str]  # human-readable list of which axes got clamped


def _clip(v: float, lo: float, hi: float, axis: str, events: list[str]) -> float:
    if v < lo:
        events.append(f"{axis}:lo({v:.1f}->{lo:.1f})")
        return lo
    if v > hi:
        events.append(f"{axis}:hi({v:.1f}->{hi:.1f})")
        return hi
    return v


def clamp_pose(
    body_yaw: float,
    head_yaw: float,
    head_pitch: float,
    head_roll: float,
) -> ClampResult:
    """Clamp each axis to its limits AND enforce the combined |delta| ≤ 65°.

    If the combined-delta limit is exceeded after axis clamping, head_yaw is
    pulled toward body_yaw until the delta is satisfied.
    """
    events: list[str] = []
    by = _clip(body_yaw, BODY_YAW_MIN, BODY_YAW_MAX, "body_yaw", events)
    hy = _clip(head_yaw, HEAD_YAW_MIN, HEAD_YAW_MAX, "head_yaw", events)
    hp = _clip(head_pitch, HEAD_PITCH_MIN, HEAD_PITCH_MAX, "head_pitch", events)
    hr = _clip(head_roll, HEAD_ROLL_MIN, HEAD_ROLL_MAX, "head_roll", events)

    delta = hy - by
    if delta > BODY_HEAD_YAW_DELTA_MAX:
        new_hy = by + BODY_HEAD_YAW_DELTA_MAX
        events.append(f"combined:hi(delta={delta:.1f},head_yaw {hy:.1f}->{new_hy:.1f})")
        hy = new_hy
    elif delta < -BODY_HEAD_YAW_DELTA_MAX:
        new_hy = by - BODY_HEAD_YAW_DELTA_MAX
        events.append(f"combined:lo(delta={delta:.1f},head_yaw {hy:.1f}->{new_hy:.1f})")
        hy = new_hy

    return ClampResult(body_yaw=by, head_yaw=hy, head_pitch=hp, head_roll=hr, clamped=events)
