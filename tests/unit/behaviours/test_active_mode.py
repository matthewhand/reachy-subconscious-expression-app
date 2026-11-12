"""Active-mode policy — config (default OFF), the upward-breach trigger predicate,
the camera-presence abort, and the cooldown lockout.

The persistent file is redirected to ``tmp_path`` so nothing touches the real
state dir.
"""

from __future__ import annotations

import json

import pytest

from reachy_subconscious_expression_app.behaviours import active_mode


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(active_mode, "ACTIVE_MODE_FILE", tmp_path / "active-mode.json")


# ---- config --------------------------------------------------------------

def test_defaults_off():
    assert active_mode.DEFAULT_ENABLED is False
    assert active_mode.enabled() is False
    assert active_mode.min_level() == "normal"
    assert active_mode.presence_grace_s() == 900.0
    assert active_mode.cooldown_s() == 30.0
    assert active_mode.config() == (
        False, "normal", 900.0, 30.0, True)


def test_set_config_roundtrip_and_persists():
    assert active_mode.set_config(
        enabled=True, min_level="quiet", presence_grace_s=120, cooldown_s=10) is True
    assert active_mode.config() == (True, "quiet", 120.0, 10.0, True)
    assert json.loads(active_mode.ACTIVE_MODE_FILE.read_text()) == {
        "enabled": True, "min_level": "quiet",
        "presence_grace_s": 120.0, "cooldown_s": 10.0,
        "dance_on_person_detection": True}


def test_set_config_rejects_bad_values():
    assert active_mode.set_config(
        enabled=True, min_level="deafening", presence_grace_s=60, cooldown_s=5) is False
    assert active_mode.set_config(
        enabled=True, min_level="normal", presence_grace_s=0, cooldown_s=5) is False
    assert active_mode.set_config(
        enabled=True, min_level="normal", presence_grace_s=60, cooldown_s=-1) is False
    assert active_mode.config() == (False, "normal", 900.0, 30.0, True)  # nothing persisted


def test_corrupt_file_falls_back_to_defaults():
    active_mode.ACTIVE_MODE_FILE.write_text("{not json")
    assert active_mode.config() == (False, "normal", 900.0, 30.0, True)


# ---- partial set_config (absent = unchanged) ------------------------------

def test_set_config_partial_keeps_other_keys():
    assert active_mode.set_config(enabled=True) is True
    assert active_mode.config() == (True, "normal", 900.0, 30.0, True)
    assert active_mode.set_config(dance_on_person_detection=False) is True
    assert active_mode.config() == (True, "normal", 900.0, 30.0, False)
    assert active_mode.set_config(min_level="loud") is True
    assert active_mode.config() == (True, "loud", 900.0, 30.0, False)


# ---- is_upward_breach ----------------------------------------------------

def test_breach_fires_on_upward_edge_at_or_above_floor():
    # floor defaults to "normal"
    assert active_mode.is_upward_breach("quiet", "normal") is True
    assert active_mode.is_upward_breach("normal", "loud") is True


def test_breach_ignores_below_floor_edges():
    # silent -> quiet IS an upward edge but does not reach the "normal" floor
    assert active_mode.is_upward_breach("silent", "quiet") is False


def test_breach_only_on_the_edge_not_a_sustained_level():
    assert active_mode.is_upward_breach("loud", "loud") is False     # no edge
    assert active_mode.is_upward_breach("loud", "normal") is False   # downward


def test_breach_honours_explicit_floor_override():
    assert active_mode.is_upward_breach("silent", "quiet", floor="quiet") is True
    assert active_mode.is_upward_breach("quiet", "normal", floor="loud") is False


# ---- should_abort (camera presence) --------------------------------------

def test_abort_after_grace_with_no_person():
    # last person sighting (== engage time) is 901s old, grace 900 -> abort
    assert active_mode.should_abort(last_person_seen_ts=100.0, now=100.0 + 901,
                                    grace=900) is True


def test_no_abort_within_grace():
    assert active_mode.should_abort(last_person_seen_ts=100.0, now=100.0 + 899,
                                    grace=900) is False


def test_recent_sighting_resets_the_window():
    # a person was seen 10s ago -> nowhere near the 900s window, stay engaged
    now = 1_000_000.0
    assert active_mode.should_abort(last_person_seen_ts=now - 10, now=now,
                                    grace=900) is False


# ---- in_cooldown ---------------------------------------------------------

def test_cooldown_none_is_never_locked():
    assert active_mode.in_cooldown(None, now=1234.0) is False


def test_cooldown_active_then_expires():
    assert active_mode.in_cooldown(1000.0, now=1000.0 + 10, cooldown=30) is True
    assert active_mode.in_cooldown(1000.0, now=1000.0 + 31, cooldown=30) is False
