"""Small reusable motion helpers (easing, intensity scaling, clip playback).

Issue #77 first slice — a later REQ introduces a single MotorArbiter; keep
these functions side-effect light and importable from tests and the executor.
"""

from .ease import MIN_INITIAL_GOTO_S, cosine_ease, ease_duration_s, minjerk_ease
from .micro import MICRO_HEAD_PRIMITIVE, MicroHeadMove
from .playback import play_move, prepare_move, rest_from_reachy
from .scale import antenna_scale_for, scale_scalar

__all__ = [
    "MIN_INITIAL_GOTO_S",
    "MICRO_HEAD_PRIMITIVE",
    "MicroHeadMove",
    "antenna_scale_for",
    "cosine_ease",
    "ease_duration_s",
    "minjerk_ease",
    "play_move",
    "prepare_move",
    "rest_from_reachy",
    "scale_scalar",
]
