"""Issue #93 — Statue stage-1: settle then hard re-seed, stuck re-seed.

On-robot: a peek-time background plus EMA 0.08 (0.02 on motion) took
~4 minutes to fade a large offset. Head pose was static — no ongoing
sag. These tests pin a hard re-seed after the settle delay.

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


def test_stale_background_stays_motion_until_hard_reseed():
    """The #93 failure mode: large offset + motion-slowed EMA never
    catches up in a few ticks. A hard re-seed after settle does."""
    gate = wm.WaveMotionGate()
    dark = _still(value=40)
    bright = _still(value=200)
    assert gate.has_motion(dark, now=1.0) is False
    for i in range(12):
        assert gate.has_motion(bright, now=2.0 + i) is True
    gate.begin_settle(now=20.0, duration_s=2.5)
    assert gate.has_motion(bright, now=20.4) is False   # settling, no trigger
    assert gate.has_motion(bright, now=21.0) is False
    assert gate.has_motion(bright, now=22.6) is False   # first post-settle seed
    assert gate.has_motion(bright.copy(), now=22.8) is False


# ---- settle window ---------------------------------------------------------


def test_settle_does_not_blend_background_into_the_new_view():
    """Frames seen during settle must not become the new background
    via EMA. Only the first post-settle frame hard-seeds."""
    gate = wm.WaveMotionGate()
    dark = _still(value=40)
    bright = _still(value=200)
    gate.has_motion(dark, now=10.0)
    gate.begin_settle(now=10.0, duration_s=2.5)
    for i in range(5):
        assert gate.has_motion(bright, now=10.1 + 0.4 * i) is False
    # Still settling: background is the old (dark) one if it exists.
    assert gate.background is not None
    # After settle: hard seed from bright, then still bright is quiet.
    assert gate.has_motion(bright, now=12.6) is False
    assert gate.has_motion(bright.copy(), now=12.8) is False
    assert gate.has_motion(_hand_block(bright), now=13.0) is True


def test_hand_triggers_on_the_next_tick_after_reseed():
    gate = wm.WaveMotionGate()
    base = _still(value=50)
    gate.has_motion(base, now=1.0)
    gate.begin_settle(now=1.0, duration_s=1.0)
    gate.has_motion(base, now=1.4)
    assert gate.has_motion(base, now=2.1) is False      # re-seed
    assert gate.has_motion(_hand_block(base), now=2.2) is True


def test_zero_settle_reseeds_immediately_then_can_trigger():
    gate = wm.WaveMotionGate()
    base = _still()
    gate.has_motion(base, now=5.0)
    gate.begin_settle(now=5.0, duration_s=0.0)
    assert gate.has_motion(base, now=5.0) is False      # immediate re-seed
    assert gate.has_motion(_hand_block(base), now=5.0) is True


# ---- stuck-motion re-seed --------------------------------------------------


def test_stuck_motion_with_no_person_reseeds():
    gate = wm.WaveMotionGate()
    dark = _still(value=40)
    bright = _still(value=200)
    gate.has_motion(dark, now=1.0)
    assert gate.has_motion(bright, now=2.0) is True
    assert gate.reseed_if_stuck(2.0, person=False, duration_s=8.0) is False
    assert gate.reseed_if_stuck(6.0, person=False, duration_s=8.0) is False
    assert gate.reseed_if_stuck(10.1, person=False, duration_s=8.0) is True
    assert gate.background is None
    assert gate.has_motion(bright, now=10.2) is False
    assert gate.has_motion(bright.copy(), now=10.3) is False


def test_stuck_motion_does_not_reseed_when_person_seen():
    gate = wm.WaveMotionGate()
    dark = _still(value=40)
    bright = _still(value=200)
    gate.has_motion(dark, now=1.0)
    gate.has_motion(bright, now=2.0)
    gate.reseed_if_stuck(2.0, person=False, duration_s=8.0)
    assert gate.reseed_if_stuck(20.0, person=True, duration_s=8.0) is False
    assert gate.background is not None
    assert gate.has_motion(bright, now=21.0) is True    # still the stale offset


def test_still_scene_clears_stuck_timer():
    gate = wm.WaveMotionGate()
    gate.has_motion(_still(), now=1.0)
    gate.reseed_if_stuck(2.0, person=False, duration_s=8.0)
    gate.note_still()
    assert gate.stuck_since is None


def test_last_frac_and_effective_thresh_are_numbers():
    gate = wm.WaveMotionGate()
    gate.has_motion(_still(), now=1.0)
    gate.has_motion(_still(), now=2.0)
    assert isinstance(gate.last_frac, float)
    assert isinstance(gate.last_effective_thresh, float)
    assert gate.last_frac >= 0.0
    assert gate.last_effective_thresh == pytest.approx(wm.DEFAULT_DIFF_THRESH)


# ---- knobs -----------------------------------------------------------------


def test_defaults_are_documented_and_sane():
    assert wm.DEFAULT_SETTLE_S == pytest.approx(2.5)
    assert wm.DEFAULT_RESEED_S == pytest.approx(8.0)
    assert wm.settle_s() == pytest.approx(2.5)
    assert wm.reseed_s() == pytest.approx(8.0)


def test_knobs_read_env_then_user_settings(monkeypatch):
    monkeypatch.setenv("REACHY_WAVE_SETTLE_S", "4")
    monkeypatch.setenv("REACHY_WAVE_RESEED_S", "12")
    assert wm.settle_s() == pytest.approx(4.0)
    assert wm.reseed_s() == pytest.approx(12.0)
    us.set_value("wave_settle_s", 1.25)
    us.set_value("wave_reseed_s", 6.0)
    assert wm.settle_s() == pytest.approx(1.25)
    assert wm.reseed_s() == pytest.approx(6.0)
