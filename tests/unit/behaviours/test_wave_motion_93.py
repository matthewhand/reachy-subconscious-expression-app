"""Issue #93 — Statue stage-1: reset/re-seed, settle window, adaptive floor.

Synthetic frames only. No camera images, no LAN / home paths.
"""

from __future__ import annotations

import numpy as np
import pytest

from reachy_subconscious_expression_app.behaviours import wave_motion as wm
from reachy_subconscious_expression_app.core import user_settings as us


def _still(h=120, w=160, value=80):
    return np.full((h, w, 3), value, dtype=np.uint8)


def _hand_block(base, x=20, y=30, bw=32, bh=36, value=210):
    f = base.copy()
    f[y:y + bh, x:x + bw] = value
    return f


def _person_block(base, x=20, y=10, bw=80, bh=90, value=210):
    """A person-sized region (~35%+ of a 160×120 frame)."""
    f = base.copy()
    f[y:y + bh, x:x + bw] = value
    return f


def _salt_flicker(base, frac, rng, delta=40):
    """Flip a fixed fraction of pixels by ``delta`` — leftover after blur
    still exceeds ``wave_diff_thresh`` (0.02) on a still scene."""
    f = base.astype(np.int16)
    n = max(1, int(base.shape[0] * base.shape[1] * frac))
    ys = rng.integers(0, base.shape[0], size=n)
    xs = rng.integers(0, base.shape[1], size=n)
    f[ys, xs] = np.clip(f[ys, xs] + delta, 0, 255)
    return f.astype(np.uint8)


def _sag_frame(base, shift):
    """Head sag: the whole view rolls down a few pixels."""
    return np.roll(base, shift=int(shift), axis=0)


# ---- reset / re-seed -------------------------------------------------------


def test_reset_reseeds_so_a_new_still_view_is_not_motion():
    gate = wm.WaveMotionGate()
    dark = _still(value=40)
    bright = _still(value=200)
    assert gate.has_motion(dark) is False
    assert gate.has_motion(bright) is True          # view change vs old bg
    gate.reset()
    assert gate.has_motion(bright) is False         # re-seed
    assert gate.has_motion(bright.copy()) is False


def test_reset_clears_noise_floor():
    gate = wm.WaveMotionGate()
    rng = np.random.default_rng(93)
    base = _still()
    gate.has_motion(base)
    for _ in range(6):
        gate.has_motion(_salt_flicker(base, 0.05, rng), now=1.0)
    assert gate.floor is not None and gate.floor > 0
    gate.reset()
    assert gate.background is None
    assert gate.floor is None


# ---- settle window ---------------------------------------------------------


def test_settle_window_suppresses_sag_then_still_scene_is_quiet():
    gate = wm.WaveMotionGate()
    base = _still(value=70)
    # Seed on the pre-torque-off view, then the head sags after release.
    assert gate.has_motion(base, now=10.0) is False
    gate.begin_settle(now=10.0, duration_s=2.5)
    sag_hits = 0
    for i in range(1, 6):
        if gate.has_motion(_sag_frame(base, i), now=10.0 + 0.3 * i):
            sag_hits += 1
    assert sag_hits == 0, "stage 1 must not trigger during the settle window"
    # After settle, the last sagged view is the still scene.
    parked = _sag_frame(base, 5)
    assert gate.has_motion(parked, now=13.0) is False
    assert gate.has_motion(parked.copy(), now=13.2) is False


def test_hand_triggers_on_the_next_tick_after_settle():
    gate = wm.WaveMotionGate()
    base = _still(value=50)
    gate.has_motion(base, now=1.0)
    gate.begin_settle(now=1.0, duration_s=1.0)
    gate.has_motion(base, now=1.4)
    assert gate.has_motion(base, now=2.1) is False
    assert gate.has_motion(_hand_block(base), now=2.2) is True


def test_zero_settle_does_not_block():
    gate = wm.WaveMotionGate()
    base = _still()
    gate.has_motion(base, now=5.0)
    gate.begin_settle(now=5.0, duration_s=0.0)
    assert gate.has_motion(_hand_block(base), now=5.0) is True


# ---- adaptive noise floor --------------------------------------------------


def test_adaptive_floor_skips_still_scene_above_fixed_thresh():
    """Salt flicker changes >2% of pixels (fires the #84 fixed thresh)
    but is still-scene noise: after the floor warms up, skip it."""
    rng = np.random.default_rng(193)
    base = _still(value=90)
    gate = wm.WaveMotionGate()
    gate.has_motion(base, now=1.0)                  # seed
    hits = 0
    n = 24
    for i in range(n):
        if gate.has_motion(_salt_flicker(base, 0.06, rng), now=2.0 + i,
                           thresh=0.02, noise_k=2.0):
            hits += 1
    assert hits / n <= 0.20, f"still-scene flicker ran motion on {hits}/{n}"
    assert gate.last_effective_thresh >= 0.02
    assert gate.last_frac > 0


def test_person_still_triggers_in_one_tick_with_warm_floor():
    rng = np.random.default_rng(293)
    base = _still(value=90)
    gate = wm.WaveMotionGate()
    gate.has_motion(base, now=1.0)
    for i in range(8):
        gate.has_motion(_salt_flicker(base, 0.05, rng), now=2.0 + i,
                        thresh=0.02, noise_k=2.0)
    assert gate.has_motion(_person_block(base), now=20.0,
                           thresh=0.02, noise_k=2.0) is True


def test_last_frac_and_effective_thresh_are_numbers():
    gate = wm.WaveMotionGate()
    gate.has_motion(_still(), now=1.0)
    gate.has_motion(_still(), now=2.0)
    assert isinstance(gate.last_frac, float)
    assert isinstance(gate.last_effective_thresh, float)
    assert gate.last_frac >= 0.0
    assert gate.last_effective_thresh >= wm.DEFAULT_DIFF_THRESH


# ---- knobs -----------------------------------------------------------------


def test_defaults_are_documented_and_sane():
    assert wm.DEFAULT_SETTLE_S == pytest.approx(2.5)
    assert wm.DEFAULT_NOISE_K == pytest.approx(2.0)
    assert 0.05 <= wm.DEFAULT_FLOOR_ALPHA <= 0.25
    assert wm.settle_s() == pytest.approx(2.5)
    assert wm.noise_k() == pytest.approx(2.0)


def test_knobs_read_env_then_user_settings(monkeypatch):
    monkeypatch.setenv("REACHY_WAVE_SETTLE_S", "4")
    monkeypatch.setenv("REACHY_WAVE_NOISE_K", "3.5")
    monkeypatch.setenv("REACHY_WAVE_FLOOR_ALPHA", "0.2")
    assert wm.settle_s() == pytest.approx(4.0)
    assert wm.noise_k() == pytest.approx(3.5)
    assert wm.floor_alpha() == pytest.approx(0.2)
    us.set_value("wave_settle_s", 1.25)
    us.set_value("wave_noise_k", 1.5)
    us.set_value("wave_floor_alpha", 0.08)
    assert wm.settle_s() == pytest.approx(1.25)
    assert wm.noise_k() == pytest.approx(1.5)
    assert wm.floor_alpha() == pytest.approx(0.08)
