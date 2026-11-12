"""Generated small head-only rotation used as a micro-expression (issue #77).

No recorded clip, no antennas, no body yaw — a ~4 deg cosine-bump nod.
"""

from __future__ import annotations

import math
from typing import Any

from .scale import MICRO_HEAD_PRIMITIVE, head_pose

MICRO_HEAD_DURATION_S = 0.6
MICRO_HEAD_PITCH_DEG = 4.0

__all__ = [
    "MICRO_HEAD_PRIMITIVE",
    "MICRO_HEAD_DURATION_S",
    "MICRO_HEAD_PITCH_DEG",
    "MicroHeadMove",
]


class MicroHeadMove:
    """Duck-typed SDK Move: head-only, antennas/body stay None (uncommanded)."""

    duration = MICRO_HEAD_DURATION_S
    sound_path = None

    def evaluate(self, t: float) -> tuple[Any, None, None]:
        dur = float(self.duration) or MICRO_HEAD_DURATION_S
        u = 0.0 if dur <= 0 else max(0.0, min(1.0, float(t) / dur))
        pitch = MICRO_HEAD_PITCH_DEG * math.sin(math.pi * u)
        return head_pose(0.0, pitch), None, None
