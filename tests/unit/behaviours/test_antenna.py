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
