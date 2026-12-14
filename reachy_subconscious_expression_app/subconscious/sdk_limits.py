"""Backward-compatibility re-export facade for :mod:`core.sdk_limits`."""

from __future__ import annotations

from ..core.sdk_limits import (  # noqa: F401
    BODY_HEAD_YAW_DELTA_MAX,
    BODY_YAW_MAX,
    BODY_YAW_MIN,
    ClampResult,
    HEAD_PITCH_MAX,
    HEAD_PITCH_MIN,
    HEAD_ROLL_MAX,
    HEAD_ROLL_MIN,
    HEAD_YAW_MAX,
    HEAD_YAW_MIN,
    _clip,
    clamp_pose,
    log,
)

__all__ = [
    "BODY_HEAD_YAW_DELTA_MAX",
    "BODY_YAW_MAX",
    "BODY_YAW_MIN",
    "ClampResult",
    "HEAD_PITCH_MAX",
    "HEAD_PITCH_MIN",
    "HEAD_ROLL_MAX",
    "HEAD_ROLL_MIN",
    "HEAD_YAW_MAX",
    "HEAD_YAW_MIN",
    "_clip",
    "clamp_pose",
    "log",
]
