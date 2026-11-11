"""Contract tests for the antenna-listening idle animation.

The module is a pure controller (no SDK, no motor lock): we test the toggle
round-trip, the legacy noise->angle mapping, and the grouped noise-CLASS band
behaviour — discrete heights, debounce hysteresis (no wiggle), and the 50 %
listening baseline. The ambient file + toggle file are isolated to ``tmp_path``.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from reachy_subconscious_expression_app.behaviours import antenna as ant


# ---- fixtures -----------------------------------------------------------


@pytest.fixture
def toggle_file(tmp_path, monkeypatch):
    p = tmp_path / "antenna-listening"
    monkeypatch.setattr(ant, "ANTENNA_LISTENING_FILE", p)
    monkeypatch.setattr(ant, "HARD_DISABLE", False)
    return p


@pytest.fixture
def ambient_file(tmp_path, monkeypatch):
    p = tmp_path / "reachy-ambient-noise.json"
    monkeypatch.setattr(ant, "AMBIENT_NOISE_FILE", p)
    return p


def _write_ambient(path: Path, **fields):
    path.write_text(json.dumps(fields))


# ---- toggle (default-on) ------------------------------------------------


def test_enabled_default_off_when_missing(toggle_file):
    assert ant.enabled() is False


def test_set_enabled_roundtrip(toggle_file):
    ant.set_enabled(True)
    assert ant.enabled() is True
    assert toggle_file.read_text().strip() == "on"
    ant.set_enabled(False)
    assert ant.enabled() is False
    assert toggle_file.read_text().strip() == "off"


def test_enabled_garbage_defaults_off(toggle_file):
    toggle_file.write_text("banana")
    assert ant.enabled() is False


def test_enabled_recognises_on_synonyms(toggle_file):
    for v in ("on", "1", "true", "yes", "ON"):
        toggle_file.write_text(v)
        assert ant.enabled() is True


def test_enabled_off_synonyms_and_empty_are_off(toggle_file):
    for v in ("off", "0", "false", "no", ""):
        toggle_file.write_text(v)
        assert ant.enabled() is False


# ---- noise -> angle -----------------------------------------------------


def test_noise_to_angle_none_is_rest():
    assert ant.noise_to_angle(None) == ant.REST_ANGLE


def test_noise_to_angle_below_floor_is_rest(monkeypatch):
    monkeypatch.setattr(ant, "NOISE_FLOOR", 0.05)
    assert ant.noise_to_angle(0.0) == ant.REST_ANGLE


def test_noise_to_angle_at_or_above_ceil_is_max(monkeypatch):
    monkeypatch.setattr(ant, "NOISE_CEIL", 0.3)
    monkeypatch.setattr(ant, "MAX_ANGLE", 1.0)
    assert ant.noise_to_angle(0.3) == 1.0
    assert ant.noise_to_angle(0.9) == 1.0


def test_noise_to_angle_midpoint(monkeypatch):
    monkeypatch.setattr(ant, "NOISE_FLOOR", 0.0)
    monkeypatch.setattr(ant, "NOISE_CEIL", 0.4)
    monkeypatch.setattr(ant, "MAX_ANGLE", 1.0)
    assert ant.noise_to_angle(0.2) == pytest.approx(0.5)


# ---- ambient reading ----------------------------------------------------


def test_read_avg_rms_prefers_5min_avg(ambient_file):
    _write_ambient(ambient_file, rms_5min_avg=0.12, rms_now=0.9)
    assert ant._read_avg_rms() == pytest.approx(0.12)


def test_read_avg_rms_falls_back_to_now(ambient_file):
    _write_ambient(ambient_file, rms_now=0.07)
    assert ant._read_avg_rms() == pytest.approx(0.07)


def test_read_avg_rms_missing_file_is_none(ambient_file):
    assert ant._read_avg_rms() is None


def test_read_avg_rms_stale_is_none(ambient_file, monkeypatch):
    _write_ambient(ambient_file, rms_5min_avg=0.2)
    monkeypatch.setattr(ant, "STALE_AFTER_S", 1.0)
    # Pretend "now" is far in the future -> file is stale.
    assert ant._read_avg_rms(now=time.time() + 100) is None


def test_read_avg_rms_garbage_is_none(ambient_file):
    ambient_file.write_text("{not json")
    assert ant._read_avg_rms() is None


# ---- listener: grouped noise-class bands --------------------------------


def test_pose_for_band_symmetric(monkeypatch):
    monkeypatch.setattr(ant, "MAX_ANGLE", 1.0)
    lis = ant.AntennaListener()
    pose = lis.pose_for_band("normal")
    # Mirror-mounted antennas: left = -right so the pair raises SYMMETRICALLY
    # (the same [-a, a] convention the neutral pose uses).
    frac = ant.DEFAULT_BAND_FRACTIONS["normal"]
    assert pose[0] == pytest.approx(-frac)
    assert pose[1] == pytest.approx(frac)
    assert pose[0] == pytest.approx(-pose[1])


def test_band_baseline_silent_is_half_raised(monkeypatch):
    monkeypatch.setattr(ant, "MAX_ANGLE", 1.0)
    lis = ant.AntennaListener()
    assert lis.pose_for_band("silent") == [pytest.approx(-0.5), pytest.approx(0.5)]


def test_band_heights_increase_with_loudness(monkeypatch):
    monkeypatch.setattr(ant, "MAX_ANGLE", 1.0)
    lis = ant.AntennaListener()
    # Use the right antenna (positive side) as the height; left is its mirror.
    heights = [lis.pose_for_band(b)[1] for b in ant.BAND_ORDER]
    assert heights == sorted(heights)          # monotonic non-decreasing
    assert heights[0] == pytest.approx(0.5)    # silent = 50 % baseline
    assert heights[-1] == pytest.approx(1.0)   # very_loud = max
    # And every band stays mirror-symmetric.
    for b in ant.BAND_ORDER:
        p = lis.pose_for_band(b)
        assert p[0] == pytest.approx(-p[1])


def test_debounce_holds_until_new_class_persists(monkeypatch):
    monkeypatch.setenv("REACHY_ANTENNA_BAND_DEBOUNCE", "2")
    lis = ant.AntennaListener()
    assert lis.band == "silent"
    lis.pose_for_classification("loud")        # 1st 'loud' — not committed yet
    assert lis.band == "silent"
    lis.pose_for_classification("loud")        # 2nd consecutive — commits
    assert lis.band == "loud"


def test_debounce_flutter_never_switches(monkeypatch):
    monkeypatch.setenv("REACHY_ANTENNA_BAND_DEBOUNCE", "2")
    lis = ant.AntennaListener()
    # Alternating classes — neither gets 2 in a row, so the antenna never moves.
    for c in ["quiet", "loud", "quiet", "loud", "quiet", "loud"]:
        lis.pose_for_classification(c)
    assert lis.band == "silent"


def test_reset_returns_to_baseline(monkeypatch):
    monkeypatch.setenv("REACHY_ANTENNA_BAND_DEBOUNCE", "1")
    lis = ant.AntennaListener()
    lis.pose_for_classification("very_loud")
    assert lis.band == "very_loud"
    lis.reset()
    assert lis.band == "silent"


def test_unknown_class_is_baseline():
    lis = ant.AntennaListener()
    lis.pose_for_classification("bogus")
    assert lis.band == "silent"


def test_pose_for_current_noise_reads_classification(ambient_file, monkeypatch):
    monkeypatch.setenv("REACHY_ANTENNA_BAND_DEBOUNCE", "1")
    monkeypatch.setattr(ant, "MAX_ANGLE", 1.0)
    _write_ambient(ambient_file, classification="loud", rms_now=0.2)
    lis = ant.AntennaListener()
    pose = lis.pose_for_current_noise()
    frac = ant.DEFAULT_BAND_FRACTIONS["loud"]
    assert pose[0] == pytest.approx(-frac)
    assert pose[1] == pytest.approx(frac)


def test_no_ambient_file_holds_baseline(ambient_file, monkeypatch):
    # No file -> classification None -> baseline (silent / 50 %), NOT rest.
    monkeypatch.setattr(ant, "MAX_ANGLE", 1.0)
    lis = ant.AntennaListener()
    assert lis.pose_for_current_noise() == [pytest.approx(-0.5), pytest.approx(0.5)]


def test_stale_ambient_holds_baseline(ambient_file, monkeypatch):
    _write_ambient(ambient_file, classification="very_loud")
    monkeypatch.setattr(ant, "STALE_AFTER_S", 1.0)
    monkeypatch.setattr(ant, "MAX_ANGLE", 1.0)
    lis = ant.AntennaListener()
    # Far-future "now" -> stale file -> baseline, not very_loud.
    assert lis.pose_for_current_noise(now=time.time() + 100) == [
        pytest.approx(-0.5), pytest.approx(0.5)]


def test_pose_two_elements():
    lis = ant.AntennaListener()
    pose = lis.pose_for_current_noise()
    assert isinstance(pose, list) and len(pose) == 2

# ---- deadband + adaptive tick (stiff-point hunting) ---------------------


def test_repeat_pose_for_current_noise_skips_motor_command(ambient_file, monkeypatch):
    monkeypatch.setenv("REACHY_ANTENNA_BAND_DEBOUNCE", "1")
    _write_ambient(ambient_file, classification="loud")
    lis = ant.AntennaListener()
    first = lis.pose_for_current_noise()
    assert first is not None and len(first) == 2
    assert lis.pose_for_current_noise() is None
    assert lis.pose_for_current_noise() is None


def test_reset_allows_a_fresh_command(ambient_file, monkeypatch):
    monkeypatch.setenv("REACHY_ANTENNA_BAND_DEBOUNCE", "1")
    _write_ambient(ambient_file, classification="silent")
    lis = ant.AntennaListener()
    assert lis.pose_for_current_noise() is not None
    assert lis.pose_for_current_noise() is None
    lis.reset()
    assert lis.pose_for_current_noise() is not None


def test_within_deadband_true_at_and_inside_threshold(monkeypatch):
    monkeypatch.setattr(ant, "POSE_DEADBAND_RAD", 0.08)
    target = [-0.50, 0.50]
    assert ant.within_deadband(target, [-0.50, 0.50]) is True
    assert ant.within_deadband(target, [-0.55, 0.57]) is True  # max delta 0.07
    assert ant.within_deadband(target, [-0.50, 0.59]) is False  # 0.09 > 0.08
    assert ant.within_deadband(target, None) is False
    assert ant.within_deadband(None, target) is False


def test_should_command_pose_skips_when_current_near_target():
    target = [-0.50, 0.50]
    # Hunting around a stiff point: live joints chatter inside the deadband.
    assert ant.should_command_pose(target, current=[-0.53, 0.54]) is False
    # Far from target: must command.
    assert ant.should_command_pose(target, current=[-0.10, 0.10]) is True
    # Last-sent hold: don't poke the same pose again.
    assert ant.should_command_pose(target, last_sent=[-0.50, 0.50]) is False
    assert ant.should_command_pose(None, current=target) is False


def test_should_command_pose_current_wins_over_stale_last_sent():
    target = [-0.75, 0.75]
    # last_sent is far (would command) but live joints are already there.
    assert ant.should_command_pose(
        target, current=[-0.76, 0.74], last_sent=[-0.50, 0.50]
    ) is False


def test_poll_interval_slows_when_near_target(monkeypatch):
    monkeypatch.setenv("REACHY_ANTENNA_UPDATE_S", "5.0")
    monkeypatch.setenv("REACHY_ANTENNA_HOLD_S", "20.0")
    assert ant.poll_interval_s(near_target=False) == pytest.approx(5.0)
    assert ant.poll_interval_s(near_target=True) == pytest.approx(20.0)
    # Hold must never be faster than the move tick.
    monkeypatch.setenv("REACHY_ANTENNA_HOLD_S", "1.0")
    assert ant.poll_interval_s(near_target=True) == pytest.approx(5.0)


def test_hard_disable_forces_enabled_and_writes_off(toggle_file, monkeypatch):
    monkeypatch.setattr(ant, "HARD_DISABLE", True)
    ant.set_enabled(True)
    assert toggle_file.read_text().strip() == "on"
    assert ant.enabled() is False
    assert ant.allow_writes() is False


def test_hard_disable_strips_antennas_and_torques_off(monkeypatch):
    monkeypatch.setattr(ant, "HARD_DISABLE", True)

    class Fake:
        def __init__(self):
            self.targets = []
            self.gotos = []
            self.ant_sets = []
            self.disabled = []

        def set_target(self, **kw):
            self.targets.append(dict(kw))

        def goto_target(self, **kw):
            self.gotos.append(dict(kw))

        def set_target_antenna_joint_positions(self, antennas):
            self.ant_sets.append(list(antennas))

        def disable_motors(self, ids=None):
            self.disabled.append(list(ids) if ids else ["all"])

        def enable_motors(self):
            self.disabled.append("enabled")

        def wake_up(self):
            self.disabled.append("woke")
            raise TimeoutError("pose confirm slow")

    r = Fake()
    ant.gate_reachy(r)
    assert r.disabled == [["left_antenna", "right_antenna"]]
    r.set_target(head="H", antennas=[0.2, -0.2])
    assert r.targets == [{"head": "H"}]
    r.goto_target(body_yaw=0.0, antennas=[0.1, -0.1])
    assert r.gotos == [{"body_yaw": 0.0}]
    assert r.set_target_antenna_joint_positions([0.5, -0.5]) is None
    assert r.ant_sets == []
    r.enable_motors()
    assert r.disabled[-1] == ["left_antenna", "right_antenna"]
    try:
        r.wake_up()
    except TimeoutError:
        pass
    assert r.disabled[-1] == ["left_antenna", "right_antenna"]


def test_hard_disable_never_rest_holds(monkeypatch):
    monkeypatch.setattr(ant, "HARD_DISABLE", True)

    class Fake:
        def __init__(self):
            self.targets = []
            self.disabled = []

        def set_target(self, **kw):
            self.targets.append(dict(kw))

        def disable_motors(self, ids=None):
            self.disabled.append(list(ids) if ids else ["all"])

    r = Fake()
    ant.gate_reachy(r, hold_rest=True)
    assert r.targets == []
    assert r.disabled == [["left_antenna", "right_antenna"]]


def test_adjacent_bands_exceed_deadband_so_they_still_move(monkeypatch):
    monkeypatch.setattr(ant, "MAX_ANGLE", 1.0)
    monkeypatch.setattr(ant, "POSE_DEADBAND_RAD", 0.08)
    lis = ant.AntennaListener()
    silent = lis.pose_for_band("silent")
    quiet = lis.pose_for_band("quiet")
    assert ant.within_deadband(quiet, silent) is False
