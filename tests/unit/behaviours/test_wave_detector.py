"""WaveDetector on synthetic pose keypoint sequences (issue #48 Success)."""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.behaviours.wave_detector import (
    WaveDetector,
    WaveParams,
    count_reversals,
)
from tests.unit.behaviours.wave_synth import (
    feed,
    pose,
    static_raised_sequence,
    wave_sequence,
)


# ---- count_reversals (zig-zag with hysteresis) ------------------------------

def test_count_reversals_basic_zigzag():
    assert count_reversals([0, 1, 0, 1, 0], 0.5) == 3


def test_count_reversals_ignores_jitter_below_swing():
    assert count_reversals([0, 0.1, -0.1, 0.1, -0.1, 0.1], 0.25) == 0


def test_count_reversals_monotonic_is_zero():
    assert count_reversals([0, 0.5, 1.0, 1.5, 2.0], 0.25) == 0


def test_count_reversals_short_or_bad_swing():
    assert count_reversals([], 0.25) == 0
    assert count_reversals([1.0], 0.25) == 0
    assert count_reversals([0, 1, 0], 0) == 0


# ---- triggers ----------------------------------------------------------------

@pytest.mark.parametrize("fps", [2.0, 4.0, 8.0])
def test_raised_oscillating_wrist_triggers(fps):
    """N oscillations of a wrist above the shoulder within T seconds fire."""
    d = WaveDetector()
    fired = feed(d, wave_sequence(hz=0.8 if fps == 2.0 else 1.2, fps=fps, seconds=4.0))
    # A long continuous wave may fire again after the post-trigger reset; the
    # controller's cooldown is what stops a retrigger. Here: it fires, and
    # the first fire lands well inside the 4 s window.
    assert fired and fired[0] <= 3.0


def test_left_hand_wave_triggers_too():
    d = WaveDetector()
    assert feed(d, wave_sequence(side="left", fps=4.0, seconds=4.0))


def test_wave_is_scale_invariant_via_shoulder_width():
    """Same wave, person twice as far away (half the pixels) still fires."""
    d = WaveDetector()
    seq = []
    for t, kps in wave_sequence(fps=4.0, seconds=4.0):
        seq.append((t, [(x / 2.0, y / 2.0, c) for x, y, c in kps]))
    full = feed(WaveDetector(), wave_sequence(fps=4.0, seconds=4.0))
    assert feed(d, seq) == full and full


def test_fires_once_then_resets():
    """A continuous long wave fires, resets, and only fires again after a
    fresh set of reversals (the controller's cooldown handles the rest)."""
    d = WaveDetector()
    fired = feed(d, wave_sequence(fps=4.0, seconds=2.0))
    after = feed(d, [(t + 2.0, k) for t, k in wave_sequence(fps=4.0, seconds=0.5)])
    assert len(fired) == 1 and after == []


# ---- must NOT trigger ---------------------------------------------------------

def test_static_raised_hand_does_not_trigger():
    d = WaveDetector()
    assert feed(d, static_raised_sequence(seconds=6.0)) == []
    assert d.hand_raised is True  # but it does report a raised hand (burst pacing)


def test_oscillating_below_shoulder_does_not_trigger():
    d = WaveDetector()
    assert feed(d, wave_sequence(raised=False, fps=4.0, seconds=5.0)) == []
    assert d.hand_raised is False


def test_low_confidence_wrist_is_ignored():
    d = WaveDetector()
    assert feed(d, wave_sequence(wrist_conf=0.1, fps=4.0, seconds=5.0)) == []


def test_low_confidence_shoulders_are_ignored():
    d = WaveDetector()
    seq = [(t, [(x, y, (0.1 if i in (5, 6) else c)) for i, (x, y, c) in enumerate(k)])
           for t, k in wave_sequence(fps=4.0, seconds=5.0)]
    assert feed(d, seq) == []


def test_too_slow_reversals_outside_window_do_not_trigger():
    """One swing every 3 s: never 2 reversals inside the 4 s window."""
    d = WaveDetector(WaveParams(window_s=4.0, min_reversals=2))
    xs = [190, 270, 190, 270, 190]
    seq = [(i * 3.0, pose(r_wrist=(x, 120.0))) for i, x in enumerate(xs)]
    assert feed(d, seq) == []


def test_small_amplitude_wave_does_not_trigger():
    d = WaveDetector()
    assert feed(d, wave_sequence(amp_px=8.0, fps=4.0, seconds=5.0)) == []


def test_lowering_the_hand_breaks_the_run():
    """Two half-waves separated by a confidently lowered hand do not add up."""
    d = WaveDetector(WaveParams(min_reversals=2, window_s=10.0))
    seq = [
        (0.0, pose(r_wrist=(190, 120))),
        (0.5, pose(r_wrist=(270, 120))),
        (1.0, pose(r_wrist=(190, 120))),   # 1 reversal
        (1.5, pose(r_wrist=(230, 340))),   # hand well down -> reset
        (2.0, pose(r_wrist=(270, 120))),
        (2.5, pose(r_wrist=(190, 120))),   # only 0 reversals in new run
    ]
    assert feed(d, seq) == []


def test_missing_person_frames_are_tolerated_mid_wave():
    d = WaveDetector()
    seq = wave_sequence(fps=4.0, seconds=4.0)
    seq = [(t, None if i == 3 else k) for i, (t, k) in enumerate(seq)]
    assert feed(d, seq)


def test_none_and_short_keypoints_are_safe():
    d = WaveDetector()
    assert d.update(None, 0.0) is False
    assert d.update([(0, 0, 1)] * 5, 0.1) is False
    assert d.hand_raised is False


def test_min_reversals_param_respected():
    strict = WaveDetector(WaveParams(min_reversals=5))
    assert feed(strict, wave_sequence(fps=4.0, seconds=2.0)) == []


def test_side_on_wave_with_far_shoulder_occluded_triggers():
    """Live miss: user side-on at a desk, far (left) shoulder low-confidence.
    The near shoulder + nose still give a midline and a scale."""
    d = WaveDetector()
    seq = [(t, [(x, y, (0.1 if i == 5 else c)) for i, (x, y, c) in enumerate(k)])
           for t, k in wave_sequence(fps=4.0, seconds=5.0)]
    assert len(feed(d, seq)) >= 1


def test_side_on_without_nose_is_ignored():
    d = WaveDetector()
    seq = [(t, [(x, y, (0.1 if i in (0, 5) else c)) for i, (x, y, c) in enumerate(k)])
           for t, k in wave_sequence(fps=4.0, seconds=5.0)]
    assert feed(d, seq) == []


# ---- live-dump regressions (anonymised numbers, issue #48) -------------------

from tests.unit.behaviours.wave_live_fixtures import desk_wave_sequence  # noqa: E402


def test_real_desk_wave_at_shoulder_height_fires():
    """Live miss: the wrist waved AROUND shoulder height (not above it) and
    zig-zagged mostly vertically; sampled at only ~1 Hz it must still fire."""
    fired = feed(WaveDetector(), desk_wave_sequence())
    assert fired and 9.0 < fired[0] < 19.0


def test_real_resting_hands_at_desk_never_raise_or_fire():
    for lo, hi in ((0.0, 9.0), (19.0, 30.0)):
        d = WaveDetector()
        for t, kps in desk_wave_sequence(lo, hi):
            assert d.update(kps, t) is False
            assert d.hand_raised is False, t


def test_elbow_stands_in_when_wrist_out_of_frame():
    """Wrist raised out of the top of the frame (low conf): an elbow above the
    shoulder line, swinging, still reads as a wave."""
    d = WaveDetector()
    seq = []
    for t, kps in wave_sequence(fps=2.0, seconds=4.0):
        k = list(kps)
        x = k[10][0]
        k[10] = (x, 0.0, 0.05)
        k[8] = (x, 180.0, 0.8)
        seq.append((t, k))
    assert feed(d, seq)


def test_drinking_glass_to_mouth_does_not_fire():
    """Hand from desk to mouth, held, then back down out of the zone."""
    path = [(380, 330), (330, 240), (300, 170), (302, 168), (299, 171),
            (330, 240), (380, 340), (380, 340)]
    seq = [(i * 0.6, pose(l_wrist=xy)) for i, xy in enumerate(path)]
    assert feed(WaveDetector(), seq) == []
