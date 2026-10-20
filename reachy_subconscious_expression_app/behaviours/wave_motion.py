"""Cheap Statue stage-1 motion gate (issue #84).

The #83 greyscale diff used strided downsample, which keeps full sensor
noise on each tiny pixel — typical webcam Gaussian noise (sigma 3–5 on
0–255) then exceeds a mean-abs threshold and pose almost never skips.

This gate:

* area-downsamples to <=64 px wide (averaging, not stride)
* converts to grayscale and applies a 3x3 box blur
* compares against a slowly-updated background (EMA)
* treats motion as a changed-pixel fraction

Default ``DEFAULT_DIFF_THRESH`` is 0.02 (2% of tiny pixels). After
area-downsample + blur, leftover noise changes <<1% of pixels above
``DEFAULT_PIXEL_DELTA``, so a static scene skips well above 80%. A
hand-sized moving block is several percent of the tiny frame and still
runs pose. Tunable at runtime via ``wave_diff_thresh`` user setting.
"""

from __future__ import annotations

from typing import Any

import numpy as np

DEFAULT_DIFF_THRESH = 0.02
DEFAULT_PIXEL_DELTA = 8.0
DEFAULT_FORCE_POSE_S = 10.0
TINY_MAX_WIDTH = 64
EMA_ALPHA = 0.08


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


class WaveMotionGate:
    """Slow background + changed-pixel-fraction motion detector."""

    def __init__(self) -> None:
        self.background: np.ndarray | None = None

    def reset(self) -> None:
        self.background = None

    def has_motion(self, frame: Any, thresh: float | None = None) -> bool:
        """True if the frame moved, or we cannot tell (opaque input)."""
        tiny = preprocess(frame)
        if tiny is None:
            return True
        return self.has_motion_tiny(tiny, thresh)

    def has_motion_tiny(self, tiny: np.ndarray,
                        thresh: float | None = None) -> bool:
        thresh = DEFAULT_DIFF_THRESH if thresh is None else float(thresh)
        prev = self.background
        if prev is None or getattr(prev, "shape", None) != tiny.shape:
            self.background = np.array(tiny, copy=True)
            return False
        frac = float(np.mean(np.abs(tiny - prev) >= DEFAULT_PIXEL_DELTA))
        motion = frac >= thresh
        alpha = EMA_ALPHA if not motion else EMA_ALPHA * 0.25
        self.background = (1.0 - alpha) * prev + alpha * tiny
        return motion
