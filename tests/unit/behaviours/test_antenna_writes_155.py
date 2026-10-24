"""Issue #155 — split antenna writes from the idle-animation toggle.

Writes (emotions, wake pose, guard, moves) are on by default. The
listening file only gates the noise-follow idle animation. Torque is
released at rest, not after every enable_motors / wake_up.
"""

from __future__ import annotations

import inspect

import pytest

from reachy_subconscious_expression_app.behaviours import antenna as ant


@pytest.fixture
def toggle_file(tmp_path, monkeypatch):
    p = tmp_path / "antenna-listening"
    monkeypatch.setattr(ant, "ANTENNA_LISTENING_FILE", p)
    monkeypatch.setattr(ant, "HARD_DISABLE", False)
    return p


@pytest.fixture
def writes_file(tmp_path, monkeypatch):
    p = tmp_path / "antenna-writes"
    monkeypatch.setattr(ant, "ANTENNA_WRITES_FILE", p)
    return p


class _Fake:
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


def test_listening_doc_no_longer_claims_missing_is_on():
    src = inspect.getsource(ant)
    assert "missing == on" not in src
    assert "missing == off" in src or "missing/malformed file means OFF" in src


def test_writes_on_by_default_when_idle_animation_off(toggle_file, writes_file):
    assert ant.enabled() is False
    assert ant.allow_writes() is True


def test_idle_toggle_does_not_gate_writes(toggle_file, writes_file):
    ant.set_enabled(False)
    assert ant.allow_writes() is True
    ant.set_enabled(True)
    assert ant.allow_writes() is True
    ant.set_allow_writes(False)
    assert ant.allow_writes() is False
    assert ant.enabled() is True


def test_hard_disable_still_blocks_writes(toggle_file, writes_file, monkeypatch):
    monkeypatch.setattr(ant, "HARD_DISABLE", True)
    ant.set_allow_writes(True)
    assert ant.allow_writes() is False
    assert ant.enabled() is False


def test_emotion_write_passes_when_idle_animation_off(toggle_file, writes_file):
    r = _Fake()
    ant.gate_reachy(r)
    r.set_target(head="H", antennas=[0.2, -0.2])
    assert r.targets == [{"head": "H", "antennas": [0.2, -0.2]}]
    r.enable_motors()
    r.wake_up()
    assert ["left_antenna", "right_antenna"] not in r.disabled


def test_writes_off_still_strips_antenna_kwargs(toggle_file, writes_file):
    ant.set_allow_writes(False)
    r = _Fake()
    ant.gate_reachy(r)
    r.set_target(head="H", antennas=[0.2, -0.2])
    assert r.targets == [{"head": "H"}]


def test_release_torque_only_at_rest(toggle_file, writes_file):
    ant.set_enabled(False)
    assert ant.should_release_at_rest(playing=False) is True
    assert ant.should_release_at_rest(playing=True) is False
    assert ant.should_release_at_rest(
        playing=False, conversation_active=True) is False
    ant.set_enabled(True)
    assert ant.should_release_at_rest(playing=False) is False
    assert ant.should_release_at_rest(playing=True) is False
