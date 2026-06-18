"""Camera-based base-yaw self-calibration for the guard patrol.

The Reachy Mini base (turntable) has NO position readback in the SDK, so we can't
tell from telemetry whether a commanded ``body_yaw`` actually rotated the base —
and the live robot showed it under-rotating badly (a commanded ~0.3 rad shifted
the camera scene only a few percent of the expected amount). This module CLOSES
THE LOOP with the one sensor we do have: the camera.

Idea
----
If the base rotates by Δyaw, the (fixed-to-the-head) camera scene shifts
horizontally by ``dx ≈ fx * tan(Δyaw)`` pixels (``fx`` = horizontal focal length
from the camera intrinsics). So by commanding a few known yaw steps and measuring
the actual horizontal scene shift (phase correlation), we recover the REALIZED
rotation per commanded radian — the "realized fraction". From that:

  * gain = 1 / realized_fraction  → multiply future commands so the base reaches
    the intended angle (also captures SIGN: a base that turns the wrong way gives
    a negative fraction → negative gain → the command is flipped automatically).
  * If the base barely moves (|fraction| below MIN_REALIZED_FRACTION) the implied
    gain is huge/unsafe, so we DO NOT apply it — that's a hardware/daemon fault,
    not a software miscalibration, and we report it instead of commanding the
    base past its range.

The cv2/measurement half and the pure-math half are split so the gain logic is
unit-testable without a camera. Everything is best-effort and clamped; a bad
measurement falls back to gain 1.0 (no correction), never a wild command.
"""

from __future__ import annotations

import logging
import math
from typing import Optional

log = logging.getLogger("guard_base_calib")

# Phase-correlation confidence floor — pairs below this are too unreliable to use.
MIN_CONFIDENCE = 0.20
# If the base realizes less than this fraction of the commanded rotation, treat it
# as NOT software-calibratable (a ~10x+ gain would just saturate / be unsafe).
MIN_REALIZED_FRACTION = 0.30
# Clamp the applied gain magnitude so a noisy measurement can never command a
# wild over-rotation. 1.0 = no correction; >1 corrects under-rotation.
GAIN_MIN, GAIN_MAX = 0.5, 3.0
# Smallest commanded step (rad) worth measuring — tiny steps are dominated by noise.
MIN_COMMANDED_STEP = 0.10
# Fallback horizontal focal length (px) if intrinsics are unavailable (Reachy
# Mini cameras sit around 550-640 px fx at 1280-wide; 600 is a safe middle).
DEFAULT_FX = 600.0


def px_to_rad(dx_px: float, fx: float) -> float:
    """Horizontal scene shift in px -> camera rotation in radians (atan model)."""
    if fx <= 0:
        return 0.0
    return math.atan2(float(dx_px), float(fx))


def compute_gain_from_deltas(
    pairs: list[tuple[float, float, float]],
) -> tuple[Optional[float], dict]:
    """Pure gain math. ``pairs`` = ``[(commanded_delta_rad, actual_delta_rad,
    confidence), ...]`` for consecutive calibration steps.

    Returns ``(gain, diagnostics)``:
      * gain is ``1 / realized_fraction``, sign-carrying, clamped to
        ``[-GAIN_MAX, -GAIN_MIN] ∪ [GAIN_MIN, GAIN_MAX]``;
      * gain is ``None`` (with a reason) when there aren't enough confident steps,
        or the base realizes too little of the command (|fraction| <
        MIN_REALIZED_FRACTION) — i.e. an unsafe/implausible correction we refuse
        to apply. ``None`` means "leave the command uncorrected / flag a fault".
    diagnostics always carries ``realized_fraction`` (or None), ``n_used``, and
    ``reason``."""
    used = [
        (c, a)
        for (c, a, conf) in pairs
        if conf >= MIN_CONFIDENCE and abs(c) >= MIN_COMMANDED_STEP
    ]
    diag: dict = {"n_total": len(pairs), "n_used": len(used),
                  "realized_fraction": None, "reason": ""}
    if len(used) < 2:
        diag["reason"] = "too few confident steps"
        return None, diag
    fracs = sorted(a / c for c, a in used)
    # median fraction (robust to one bad pair)
    mid = len(fracs) // 2
    frac = fracs[mid] if len(fracs) % 2 else (fracs[mid - 1] + fracs[mid]) / 2.0
    diag["realized_fraction"] = frac
    if abs(frac) < MIN_REALIZED_FRACTION:
        diag["reason"] = (f"base under-rotates (realized {frac:.0%} of command) "
                          f"— hardware/daemon, not software-calibratable")
        return None, diag
    gain = 1.0 / frac
    sign = -1.0 if gain < 0 else 1.0
    gain = sign * max(GAIN_MIN, min(GAIN_MAX, abs(gain)))
    diag["reason"] = "ok"
    return gain, diag


def measure_shift_px(img_a, img_b) -> tuple[float, float]:
    """Horizontal scene shift (px) + confidence between two grayscale frames via
    phase correlation. Frames are resized to a common width and Hann-windowed.
    Returns ``(dx_px_at_native_width, confidence)``; ``(0.0, 0.0)`` on any error.

    The shift is rescaled back to the INPUT width so callers can mix it with the
    native ``fx``. Best-effort — never raises."""
    try:
        import cv2
        import numpy as np

        a = np.asarray(img_a)
        b = np.asarray(img_b)
        if a.ndim == 3:
            a = cv2.cvtColor(a, cv2.COLOR_BGR2GRAY)
        if b.ndim == 3:
            b = cv2.cvtColor(b, cv2.COLOR_BGR2GRAY)
        native_w = a.shape[1]
        W, H = 320, 180
        af = cv2.resize(a, (W, H)).astype(np.float32)
        bf = cv2.resize(b, (W, H)).astype(np.float32)
        win = cv2.createHanningWindow((W, H), cv2.CV_32F)
        (dx, _dy), resp = cv2.phaseCorrelate(af * win, bf * win)
        # rescale dx from the 320-wide working image back to native width.
        return float(dx) * (native_w / float(W)), float(resp)
    except Exception:  # noqa: BLE001 — calibration must never wedge the patrol
        log.debug("measure_shift_px failed (non-fatal)", exc_info=True)
        return 0.0, 0.0


def calibrate(samples: list[tuple[float, object]], fx: float
              ) -> tuple[Optional[float], dict]:
    """End-to-end gain from ``[(commanded_yaw_rad, gray_or_bgr_frame), ...]``
    (consecutive calibration captures) + the camera focal length ``fx``.

    Builds (commanded_delta, actual_delta_rad, confidence) for each consecutive
    pair (actual via :func:`measure_shift_px` + :func:`px_to_rad`) and defers to
    :func:`compute_gain_from_deltas`. Returns ``(gain | None, diagnostics)``."""
    pairs: list[tuple[float, float, float]] = []
    for i in range(len(samples) - 1):
        c0, f0 = samples[i]
        c1, f1 = samples[i + 1]
        if f0 is None or f1 is None:
            continue
        dx, conf = measure_shift_px(f0, f1)
        actual = px_to_rad(dx, fx)
        pairs.append((float(c1) - float(c0), actual, conf))
    return compute_gain_from_deltas(pairs)
