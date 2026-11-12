"""Issue #84 — cheap Statue stage-1 motion gate.

Synthetic frames only (no camera images). Preprocess must be robust to
webcam-like Gaussian noise, and a hand-sized moving block must still count
as motion.
"""

from __future__ import annotations

import numpy as np
import pytest

from reachy_subconscious_expression_app.behaviours import wave_motion as wm


def _still(h=120, w=160, value=80):
    return np.full((h, w, 3), value, dtype=np.uint8)


def _noisy(base, sigma, rng):
    noise = rng.normal(0.0, sigma, base.shape)
    return np.clip(base.astype(np.float32) + noise, 0, 255).astype(np.uint8)


def _hand_block(base, x=20, y=30, bw=32, bh=36, value=210):
    """A roughly hand-sized bright block (≈5–8% of a 160×120 frame)."""
    f = base.copy()
    f[y:y + bh, x:x + bw] = value
    return f


def test_preprocess_is_grayscale_and_at_most_64_wide():
    tiny = wm.preprocess(_still(240, 320))
    assert tiny is not None
    assert tiny.ndim == 2
    assert tiny.shape[1] <= 64
    assert tiny.dtype == np.float32


def test_preprocess_opaque_frame_is_none():
    assert wm.preprocess(object()) is None
    assert wm.preprocess(None) is None


def test_identical_frames_are_not_motion():
    gate = wm.WaveMotionGate()
    frame = _still()
    assert gate.has_motion(frame) is False          # first sample seeds background
    assert gate.has_motion(frame.copy()) is False


def test_gaussian_noise_sigma_3_to_5_skips(seed=84):
    """Static scene + typical sensor noise must skip well above 80%."""
    rng = np.random.default_rng(seed)
    base = _still()
    gate = wm.WaveMotionGate()
    assert gate.has_motion(_noisy(base, 4.0, rng)) is False
    hits = 0
    n = 40
    for _ in range(n):
        if gate.has_motion(_noisy(base, 4.0, rng)):
            hits += 1
    assert hits / n <= 0.20, f"noise triggered motion on {hits}/{n} frames"


def test_moving_hand_sized_block_is_motion():
    gate = wm.WaveMotionGate()
    base = _still()
    assert gate.has_motion(base) is False
    assert gate.has_motion(_hand_block(base, x=20)) is True
    assert gate.has_motion(_hand_block(base, x=70)) is True


def test_default_thresh_is_changed_pixel_fraction():
    assert 0.005 <= wm.DEFAULT_DIFF_THRESH <= 0.05
    # Documented default: 2% of tiny pixels after blur, so leftover noise
    # (<<1% after area-downsample) skips and a hand-sized block (~5%+) runs.
    assert wm.DEFAULT_DIFF_THRESH == pytest.approx(0.02)
