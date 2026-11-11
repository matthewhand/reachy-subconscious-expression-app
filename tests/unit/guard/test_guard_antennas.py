"""Guard dual-antenna controller — mic left, person-CV right; half-mast rest."""

from __future__ import annotations

import json
import time

import pytest

from reachy_subconscious_expression_app.guard import antennas as A


@pytest.fixture(autouse=True)
def _isolate_ambient(tmp_path, monkeypatch):
    f = tmp_path / "ambient.json"
    monkeypatch.setattr(A, "AMBIENT_NOISE_FILE", f)
    from reachy_subconscious_expression_app.behaviours import antenna as antenna_mod
    monkeypatch.setattr(antenna_mod, "HARD_DISABLE", False)
    monkeypatch.setattr(antenna_mod, "ANTENNA_LISTENING_FILE", tmp_path / "antenna-listening")
    antenna_mod.set_enabled(True)
    return f


def _write_rms(path, rms: float, *, suppressed: bool = False):
    path.write_text(json.dumps({
        "ts": time.time(),
        "rms_now": rms,
        "rms_5min_avg": rms,
        "classification": "normal",
        "suppressed": suppressed,
    }))


def test_rms_to_angle_bounds():
    assert A.rms_to_angle(None) == pytest.approx(A.REST_ANGLE)
    assert A.rms_to_angle(0.0) == pytest.approx(A.REST_ANGLE)
    assert A.rms_to_angle(1.0) == pytest.approx(A.MAX_ANGLE)
    mid = A.rms_to_angle(A.MIC_NOISE_CEIL / 2.0)
    assert A.REST_ANGLE < mid < A.MAX_ANGLE


def test_starts_at_half_mast():
    c = A.GuardAntennaController()
    assert c.mic_angle == pytest.approx(A.REST_ANGLE)
    assert c.cv_angle == pytest.approx(A.REST_ANGLE)
    assert c.pose() == pytest.approx([-A.REST_ANGLE, A.REST_ANGLE])


def test_person_label_helpers():
    assert A.labels_include_person(["dog"]) is False
    assert A.labels_include_person(["person"]) is True
    assert A.labels_include_person(["face"]) is True

    class D:
        def __init__(self, label):
            self.label = label

    assert A.detections_include_person([D("cat")]) is False
    assert A.detections_include_person([D("person"), D("dog")]) is True
    assert A.detections_include_person([{"label": "body"}]) is True


def test_cv_steps_to_full_in_two_or_three():
    c = A.GuardAntennaController()
    assert c.cv_angle == pytest.approx(A.REST_ANGLE)
    # 3 steps → full
    for i in range(A.CV_STEPS_TO_FULL):
        changed = c.note_person(True)
        assert changed is True
    assert c.cv_angle == pytest.approx(A.MAX_ANGLE)
    # further hits are no-ops at ceiling
    assert c.note_person(True) is False
    assert c.cv_angle == pytest.approx(A.MAX_ANGLE)
    # clear steps down toward half mast (not full-down)
    assert c.note_person(False) is True
    assert c.cv_angle < A.MAX_ANGLE
    for _ in range(A.CV_STEPS_TO_FULL):
        c.note_person(False)
    assert c.cv_angle == pytest.approx(A.REST_ANGLE)


def test_mic_rate_limit_and_delta_gate(tmp_path, monkeypatch):
    ambient = A.AMBIENT_NOISE_FILE
    c = A.GuardAntennaController()
    _write_rms(ambient, 0.25)
    t0 = 1000.0
    assert c.tick_mic(now_mono=t0) is True
    assert c.mic_angle > A.REST_ANGLE
    # Same second — blocked by rate limit even if RMS jumps
    _write_rms(ambient, 0.30)
    assert c.tick_mic(now_mono=t0 + 0.2) is False
    # Same target after 1s → False (no rise needed, no decay)
    c._mic_angle = A.rms_to_angle(0.20)
    assert c.tick_mic(now_mono=t0 + 2.1, rms=0.20) is False
    # Louder after 1s → jump up
    assert c.tick_mic(now_mono=t0 + 3.2, rms=0.30) is True
    assert c.mic_angle == pytest.approx(A.rms_to_angle(0.30))


def test_mic_decays_gradually_to_half_mast():
    c = A.GuardAntennaController()
    t0 = 5000.0
    # Peak raise
    assert c.tick_mic(now_mono=t0, rms=0.30) is True
    peak = c.mic_angle
    assert peak == pytest.approx(A.MAX_ANGLE)
    # Silence: each 1s tick drops toward half mast, not full-down
    assert c.tick_mic(now_mono=t0 + 1.0, rms=0.0) is True
    mid = c.mic_angle
    assert A.REST_ANGLE < mid < peak
    assert mid == pytest.approx(max(A.REST_ANGLE, peak - A.MIC_DECAY_PER_S), abs=1e-6)
    # Continues easing down
    assert c.tick_mic(now_mono=t0 + 2.0, rms=0.0) is True
    assert c.mic_angle < mid
    # After enough ticks, rests at half mast
    for i in range(1, 12):
        c.tick_mic(now_mono=t0 + 2.0 + i, rms=0.0)
    assert c.mic_angle == pytest.approx(A.REST_ANGLE)


def test_pose_mirror_convention():
    c = A.GuardAntennaController()
    c._mic_angle = 0.5
    c._cv_angle = 0.8
    pose = c.pose()
    assert pose == pytest.approx([-0.5, 0.8])


def test_apply_skips_unchanged_and_calls_set_target():
    c = A.GuardAntennaController()
    c._mic_angle = 0.4
    c._cv_angle = 0.2
    calls = []

    class R:
        def set_target(self, antennas=None, **k):
            calls.append(list(antennas))

    r = R()
    assert c.apply(r) is True
    assert calls == [[-0.4, 0.2]]
    assert c.apply(r) is False  # unchanged
    assert len(calls) == 1
    c.note_person(True)
    assert c.apply(r) is True
    assert len(calls) == 2


def test_reset_half_mast_vs_stow():
    c = A.GuardAntennaController()
    c.note_person(True)
    c.note_person(True)
    c._mic_angle = 0.7
    c.reset()
    assert c.mic_angle == pytest.approx(A.REST_ANGLE)
    assert c.cv_angle == pytest.approx(A.REST_ANGLE)
    assert c.pose() == pytest.approx([-A.REST_ANGLE, A.REST_ANGLE])
    c.reset(stow=True)
    assert c.mic_angle == 0.0
    assert c.cv_angle == 0.0
    assert c.pose() == [0.0, 0.0]


def test_suppressed_ambient_holds_half_mast(tmp_path):
    ambient = A.AMBIENT_NOISE_FILE
    _write_rms(ambient, 0.3, suppressed=True)
    c = A.GuardAntennaController()
    # First tick may still "change" if we wrote target REST and already REST
    assert c.tick_mic(now_mono=1.0) is False
    assert c.mic_angle == pytest.approx(A.REST_ANGLE)


def test_flourish_lockon_sweeps_up_halfmast_then_restores():
    c = A.GuardAntennaController()
    c._mic_angle = 0.6
    c._cv_angle = 0.7
    calls = []
    sleeps = []

    class R:
        def set_target(self, antennas=None, **k):
            calls.append(list(antennas))

    c.flourish_lockon(R(), sleep=sleeps.append, cycles=2, half_s=0.1)
    # 2 cycles × (up, half-mast) + restore pose
    assert len(calls) >= 4
    ups = [a for a in calls if a == [-A.MAX_ANGLE, A.MAX_ANGLE]]
    rests = [a for a in calls if a == [-A.REST_ANGLE, A.REST_ANGLE]]
    assert len(ups) == 2
    assert len(rests) == 2
    # Restored dual-channel pose last
    assert calls[-1] == pytest.approx([-0.6, 0.7])
    assert len(sleeps) == 4  # 2 cycles × 2 holds
