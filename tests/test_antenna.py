"""Contract tests for M69 — antenna-listening idle animation.

The module is a pure controller (no SDK, no motor lock): we test the toggle
round-trip, the noise->angle mapping, and the stateful "pick one antenna and
stick with it until reset" behaviour. The ambient file + toggle file are
isolated to ``tmp_path``.
"""

from __future__ import annotations

import json
import random
import time
from pathlib import Path

import pytest

from reachy_subconscious_expression_app import antenna as ant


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


def test_enabled_default_on_when_missing(toggle_file):
    assert ant.enabled() is True


def test_set_enabled_roundtrip(toggle_file):
    ant.set_enabled(False)
    assert ant.enabled() is False
    assert toggle_file.read_text().strip() == "off"
    ant.set_enabled(True)
    assert ant.enabled() is True
    assert toggle_file.read_text().strip() == "on"


def test_enabled_garbage_defaults_on(toggle_file):
    toggle_file.write_text("banana")
    assert ant.enabled() is True


def test_enabled_recognises_off_synonyms(toggle_file):
    for v in ("off", "0", "false", "no", "OFF"):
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


# ---- listener: pick-and-stick -------------------------------------------


def test_listener_picks_one_antenna_and_sticks():
    # Seed so the first choice is deterministic.
    lis = ant.AntennaListener(rng=random.Random(0))
    pose1 = lis.pose_for(0.2)
    chosen = lis.chosen
    assert chosen in (ant.LEFT, ant.RIGHT)
    # Other antenna at rest; chosen raised.
    other = ant.RIGHT if chosen == ant.LEFT else ant.LEFT
    assert pose1[other] == ant.REST_ANGLE
    assert pose1[chosen] > ant.REST_ANGLE
    # Repeated calls keep the same antenna.
    for _ in range(5):
        pose = lis.pose_for(0.2)
        assert lis.chosen == chosen


class _ScriptedRng:
    """rng.choice() returns the next value from a scripted sequence."""

    def __init__(self, seq):
        self._seq = list(seq)
        self._i = 0

    def choice(self, _options):
        v = self._seq[self._i % len(self._seq)]
        self._i += 1
        return v


def test_listener_reset_repicks():
    # Scripted to pick LEFT first, then RIGHT after reset — proves reset
    # genuinely re-randomises rather than re-using the prior choice.
    lis = ant.AntennaListener(rng=_ScriptedRng([ant.LEFT, ant.RIGHT]))
    lis.pose_for(0.2)
    assert lis.chosen == ant.LEFT
    lis.reset()
    assert lis.chosen is None
    lis.pose_for(0.2)
    assert lis.chosen == ant.RIGHT


def test_listener_pose_two_elements():
    lis = ant.AntennaListener(rng=random.Random(1))
    pose = lis.pose_for(0.1)
    assert isinstance(pose, list)
    assert len(pose) == 2


def test_listener_pose_for_current_noise(ambient_file, monkeypatch):
    monkeypatch.setattr(ant, "NOISE_FLOOR", 0.0)
    monkeypatch.setattr(ant, "NOISE_CEIL", 0.4)
    monkeypatch.setattr(ant, "MAX_ANGLE", 1.0)
    _write_ambient(ambient_file, rms_5min_avg=0.2)
    lis = ant.AntennaListener(rng=random.Random(2))
    pose = lis.pose_for_current_noise()
    chosen = lis.chosen
    assert pose[chosen] == pytest.approx(0.5)


def test_listener_no_noise_holds_rest(ambient_file):
    # No ambient file -> rms None -> both antennas at rest.
    lis = ant.AntennaListener(rng=random.Random(3))
    pose = lis.pose_for_current_noise()
    assert pose == [ant.REST_ANGLE, ant.REST_ANGLE]
