"""Cheap Statue stage-1 motion gate (issues #84 / #93).

The #83 greyscale diff used strided downsample, which keeps full sensor
noise on each tiny pixel — typical webcam Gaussian noise (sigma 3–5 on
0–255) then exceeds a mean-abs threshold and pose almost never skips.

This gate:

* area-downsamples to <=64 px wide (averaging, not stride)
* converts to grayscale and applies a 3x3 box blur
* compares against a slowly-updated background (EMA)
* treats motion as a changed-pixel fraction
* after torque-off or a mode change, waits a short settle delay and
  then **hard re-seeds** the background from the current frame (issue
  #93). A peek-time background plus EMA 0.08 (0.02 on motion frames)
  takes minutes to fade a large offset below the 8-level pixel delta.
* if stage 1 flags motion for ``wave_reseed_s`` with no person/wave,
  hard re-seed again (stuck false-positive)

Default ``DEFAULT_DIFF_THRESH`` is 0.02 (2% of tiny pixels). After
area-downsample + blur, leftover noise changes <<1% of pixels above
``DEFAULT_PIXEL_DELTA``, so a static scene skips well above 80%. A
hand-sized moving block is several percent of the tiny frame and still
runs pose. Tunable at runtime via user settings / ``REACHY_WAVE_*`` env.
"""

from __future__ import annotations

import os
import time
from typing import Any

import numpy as np

DEFAULT_DIFF_THRESH = 0.02
DEFAULT_PIXEL_DELTA = 8.0
DEFAULT_FORCE_POSE_S = 10.0
DEFAULT_SETTLE_S = 2.5
DEFAULT_RESEED_S = 8.0
TINY_MAX_WIDTH = 64
EMA_ALPHA = 0.08

SETTLE_LO, SETTLE_HI = 0.0, 15.0
RESEED_LO, RESEED_HI = 2.0, 60.0


def preprocess(frame: Any) -> np.ndarray | None:
    """<=64 px wide grayscale float32, 3x3 box-blurred. None if opaque."""
    try:
        arr = np.asarray(frame)
    except Exception:
        return None
    if getattr(arr, "ndim", 0) < 2 or getattr(arr, "size", 0) == 0:
        return None
    if arr.ndim == 3:
        arr = arr[..., :3].mean(axis=2) if arr.shape[-1] >= 3 else arr[..., 0]
    try:
        arr = arr.astype(np.float32, copy=False)
    except Exception:
        return None
    h, w = arr.shape[:2]
    if w > TINY_MAX_WIDTH:
        arr = _area_downsample(arr, TINY_MAX_WIDTH)
    return _box_blur3(arr)


def _area_downsample(arr: np.ndarray, max_w: int) -> np.ndarray:
    """Integer-factor block mean so sensor noise is averaged down."""
    h, w = arr.shape[:2]
    factor = max(1, w // max_w)
    nh = h - (h % factor)
    nw = w - (w % factor)
    if nh < factor or nw < factor:
        return arr
    block = arr[:nh, :nw]
    th, tw = nh // factor, nw // factor
    return block.reshape(th, factor, tw, factor).mean(axis=(1, 3))


def _box_blur3(arr: np.ndarray) -> np.ndarray:
    p = np.pad(arr, 1, mode="edge")
    return (
        p[:-2, :-2] + p[:-2, 1:-1] + p[:-2, 2:]
        + p[1:-1, :-2] + p[1:-1, 1:-1] + p[1:-1, 2:]
        + p[2:, :-2] + p[2:, 1:-1] + p[2:, 2:]
    ) / 9.0


def _float_env(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _clip(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(v)))


def _setting(key: str, default: float, lo: float, hi: float) -> float:
    try:
        from ..core import user_settings
        v = user_settings.get(key)
        if v is not None:
            return _clip(float(v), lo, hi)
    except Exception:
        pass
    return _clip(default, lo, hi)


def settle_s() -> float:
    """User setting wins, then ``REACHY_WAVE_SETTLE_S``, then 2.5 s."""
    return _setting("wave_settle_s",
                    _float_env("REACHY_WAVE_SETTLE_S", DEFAULT_SETTLE_S),
                    SETTLE_LO, SETTLE_HI)


def reseed_s() -> float:
    """User setting wins, then ``REACHY_WAVE_RESEED_S``, then 8 s."""
    return _setting("wave_reseed_s",
                    _float_env("REACHY_WAVE_RESEED_S", DEFAULT_RESEED_S),
                    RESEED_LO, RESEED_HI)


class WaveMotionGate:
    """Slow background + changed-pixel-fraction motion detector."""

    def __init__(self) -> None:
        self.background: np.ndarray | None = None
        self.settle_until: float = 0.0
        self.pending_reseed: bool = False
        self.stuck_since: float | None = None
        self.last_frac: float = 0.0
        self.last_effective_thresh: float = DEFAULT_DIFF_THRESH
        self.last_settling: bool = False

    def reset(self) -> None:
        """Drop the background so the next eligible frame hard-seeds."""
        self.background = None
        self.pending_reseed = False
        self.stuck_since = None
        self.last_frac = 0.0

    def begin_settle(self, now: float, duration_s: float) -> None:
        """Hold stage-1 triggers, then hard re-seed from the current frame.

        Does not blend the background during the wait — that is the #93
        failure mode (slow EMA never catches a peek-sized offset).
        """
        self.pending_reseed = True
        self.stuck_since = None
        self.settle_until = float(now) + max(0.0, float(duration_s))

    def settling(self, now: float | None = None) -> bool:
        t = time.monotonic() if now is None else float(now)
        return t < self.settle_until

    def reseed_if_stuck(self, now: float, *, person: bool,
                        duration_s: float | None = None) -> bool:
        """Hard re-seed after N seconds of motion with no person/wave.

        Returns True when the background was dropped (next frame seeds).
        """
        if person:
            self.stuck_since = None
            return False
        if self.stuck_since is None:
            self.stuck_since = float(now)
            return False
        dur = reseed_s() if duration_s is None else float(duration_s)
        if float(now) - self.stuck_since < dur:
            return False
        self.pending_reseed = True
        self.background = None
        self.stuck_since = None
        self.last_frac = 0.0
        return True

    def note_still(self) -> None:
        self.stuck_since = None

    def has_motion(self, frame: Any, thresh: float | None = None,
                   *, now: float | None = None) -> bool:
        """True if the frame moved, or we cannot tell (opaque input)."""
        tiny = preprocess(frame)
        if tiny is None:
            return True
        return self.has_motion_tiny(tiny, thresh, now=now)

    def has_motion_tiny(self, tiny: np.ndarray,
                        thresh: float | None = None,
                        *, now: float | None = None) -> bool:
        thresh = DEFAULT_DIFF_THRESH if thresh is None else float(thresh)
        t = time.monotonic() if now is None else float(now)
        settling = t < self.settle_until
        self.last_settling = settling
        self.last_effective_thresh = thresh

        prev = self.background
        can_compare = (prev is not None
                       and getattr(prev, "shape", None) == tiny.shape)
        if can_compare:
            frac = float(np.mean(np.abs(tiny - prev) >= DEFAULT_PIXEL_DELTA))
            self.last_frac = frac
        else:
            frac = 0.0
            self.last_frac = 0.0

        if settling:
            # Keep the old background for heartbeat diffs only. Do not EMA
            # it — a large peek offset takes minutes to fade at alpha 0.02.
            return False

        if self.pending_reseed or not can_compare:
            self.background = np.array(tiny, copy=True)
            self.pending_reseed = False
            self.stuck_since = None
            self.last_frac = 0.0
            return False

        motion = frac >= thresh
        alpha = EMA_ALPHA if not motion else EMA_ALPHA * 0.25
        self.background = (1.0 - alpha) * prev + alpha * tiny
        return motion
