"""Auto-sleep config — default OFF, persistent, validated.

The persistent file is redirected to ``tmp_path`` so nothing touches the real
state dir.
"""

from __future__ import annotations

import json

import pytest

from reachy_subconscious_expression_app.behaviours import autosleep


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(autosleep, "AUTOSLEEP_FILE", tmp_path / "autosleep.json")


def test_default_is_off():
    assert autosleep.enabled() is False
    assert autosleep.idle_s() == autosleep.DEFAULT_IDLE_S
    assert autosleep.config() == (False, autosleep.DEFAULT_IDLE_S)


def test_set_config_roundtrip():
    assert autosleep.set_config(enabled=True, idle_s=60) is True
    assert autosleep.enabled() is True
    assert autosleep.idle_s() == 60.0
    assert autosleep.config() == (True, 60.0)


def test_set_config_persists_to_file():
    autosleep.set_config(enabled=True, idle_s=42)
    assert json.loads(autosleep.AUTOSLEEP_FILE.read_text()) == {
        "enabled": True, "idle_s": 42.0}


def test_set_config_rejects_nonpositive_idle():
    assert autosleep.set_config(enabled=True, idle_s=0) is False
    assert autosleep.set_config(enabled=True, idle_s=-5) is False
    assert autosleep.config() == (False, autosleep.DEFAULT_IDLE_S)  # nothing persisted


def test_set_config_rejects_bad_types():
    assert autosleep.set_config(enabled=True, idle_s="abc") is False


def test_set_config_partial_keeps_other_key():
    assert autosleep.set_config(enabled=True, idle_s=60) is True
    assert autosleep.set_config(idle_s=30) is True          # enabled unchanged
    assert autosleep.config() == (True, 30.0)
    assert autosleep.set_config(enabled=False) is True      # idle_s unchanged
    assert autosleep.config() == (False, 30.0)
    assert json.loads(autosleep.AUTOSLEEP_FILE.read_text()) == {
        "enabled": False, "idle_s": 30.0}


def test_set_config_partial_still_validates_provided_idle():
    autosleep.set_config(enabled=True, idle_s=60)
    assert autosleep.set_config(idle_s=0) is False
    assert autosleep.set_config(idle_s="abc") is False
    assert autosleep.config() == (True, 60.0)               # untouched


def test_corrupt_file_falls_back_to_default():
    autosleep.AUTOSLEEP_FILE.write_text("{not json")
    assert autosleep.config() == (False, autosleep.DEFAULT_IDLE_S)


def test_missing_key_falls_back():
    autosleep.AUTOSLEEP_FILE.write_text(json.dumps({"enabled": True}))  # no idle_s
    assert autosleep.config() == (False, autosleep.DEFAULT_IDLE_S)


def test_nonpositive_idle_in_file_uses_default_idle():
    autosleep.AUTOSLEEP_FILE.write_text(json.dumps({"enabled": True, "idle_s": 0}))
    assert autosleep.config() == (True, autosleep.DEFAULT_IDLE_S)
