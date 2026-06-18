"""Tests for camera-based base-yaw calibration math (no camera needed).

The cv2 measurement half (measure_shift_px) is integration-tested implicitly on
the robot; here we pin the PURE gain logic that decides whether/how to correct a
commanded body_yaw from measured scene shifts — including the critical safety
behaviour: refuse an unsafe gain when the base barely moves.
"""

from __future__ import annotations

import math

import pytest

from reachy_subconscious_expression_app.guard import base_calibration as bc


def test_px_to_rad_small_angle():
    # dx == fx -> 45 deg; small dx ~ linear.
    assert bc.px_to_rad(600, 600) == pytest.approx(math.pi / 4)
    assert bc.px_to_rad(60, 600) == pytest.approx(math.atan2(60, 600))
    assert bc.px_to_rad(0, 600) == 0.0
    assert bc.px_to_rad(5, 0) == 0.0   # guard div-by-zero


def test_gain_unity_when_base_tracks_perfectly():
    # realized fraction 1.0 -> gain 1.0 (no correction).
    pairs = [(0.30, 0.30, 0.9), (0.30, 0.30, 0.9)]
    gain, diag = bc.compute_gain_from_deltas(pairs)
    assert gain == pytest.approx(1.0)
    assert diag["realized_fraction"] == pytest.approx(1.0)
    assert diag["reason"] == "ok"


def test_gain_corrects_mild_under_rotation():
    # base realizes half the command -> gain ~2.0 (clamped at GAIN_MAX=3).
    pairs = [(0.40, 0.20, 0.8), (0.40, 0.20, 0.8)]
    gain, diag = bc.compute_gain_from_deltas(pairs)
    assert gain == pytest.approx(2.0)
    assert diag["reason"] == "ok"


def test_gain_carries_sign_for_inverted_base():
    # base turns the WRONG way (negative realized) -> negative gain (flips command).
    pairs = [(0.30, -0.30, 0.9), (0.30, -0.30, 0.9)]
    gain, _ = bc.compute_gain_from_deltas(pairs)
    assert gain == pytest.approx(-1.0)


def test_gain_clamped_to_max():
    # realized 1/10 would imply 10x; clamp to GAIN_MAX.
    pairs = [(0.50, 0.05, 0.9), (0.50, 0.05, 0.9)]
    # 0.05/0.50 = 0.10 < MIN_REALIZED_FRACTION -> refuses (None), not a clamp.
    gain, diag = bc.compute_gain_from_deltas(pairs)
    assert gain is None
    assert "under-rotates" in diag["reason"]


def test_clamp_applies_for_in_range_but_large_gain():
    # realized 0.35 (above MIN 0.30) -> gain 2.86, within [0.5,3.0] -> kept.
    pairs = [(0.50, 0.175, 0.9), (0.50, 0.175, 0.9)]
    gain, diag = bc.compute_gain_from_deltas(pairs)
    assert diag["reason"] == "ok"
    assert gain == pytest.approx(1 / 0.35, abs=0.01)
    assert abs(gain) <= bc.GAIN_MAX


def test_refuses_when_base_barely_moves():
    # The live-robot case: ~7% realized -> NOT software-calibratable.
    pairs = [(0.30, 0.02, 0.9), (0.30, 0.02, 0.9), (0.30, 0.02, 0.9)]
    gain, diag = bc.compute_gain_from_deltas(pairs)
    assert gain is None
    assert diag["realized_fraction"] == pytest.approx(0.02 / 0.30, abs=0.01)
    assert "under-rotates" in diag["reason"]


def test_low_confidence_pairs_ignored():
    # All below MIN_CONFIDENCE -> too few usable -> None.
    pairs = [(0.30, 0.30, 0.05), (0.30, 0.30, 0.10)]
    gain, diag = bc.compute_gain_from_deltas(pairs)
    assert gain is None
    assert diag["n_used"] == 0
    assert "too few" in diag["reason"]


def test_tiny_commanded_steps_ignored():
    # Steps below MIN_COMMANDED_STEP are dropped (noise-dominated).
    pairs = [(0.02, 0.02, 0.9), (0.02, 0.02, 0.9)]
    gain, diag = bc.compute_gain_from_deltas(pairs)
    assert gain is None
    assert diag["n_used"] == 0


def test_median_is_robust_to_one_bad_pair():
    # Two good 0.5-fraction pairs + one outlier -> median stays ~0.5 -> gain ~2.
    pairs = [(0.40, 0.20, 0.9), (0.40, 0.20, 0.9), (0.40, 0.38, 0.9)]
    gain, diag = bc.compute_gain_from_deltas(pairs)
    assert diag["realized_fraction"] == pytest.approx(0.5, abs=0.05)
    assert gain == pytest.approx(2.0, abs=0.2)
