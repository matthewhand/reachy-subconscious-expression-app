"""Idle mode policy — config (default ON, 15-min sleep, 45 s animations), pure
timing predicates, and the idle-animation picker.

The persistent file is redirected to ``tmp_path`` so nothing touches the real
state dir.
"""

from __future__ import annotations

import json
import random

import pytest

from reachy_subconscious_expression_app.behaviours import idle_mode


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(idle_mode, "IDLE_MODE_FILE", tmp_path / "idle-mode.json")


# ---- config --------------------------------------------------------------

def test_defaults_on_15min():
    assert idle_mode.enabled() is True
    assert idle_mode.sleep_after_s() == 900.0
    assert idle_mode.animate_every_s() == 45.0
    assert idle_mode.config() == (True, 900.0, 45.0)
    # Still-alive animations must fire before idle escalates to sleep.
    assert idle_mode.DEFAULT_ANIMATE_EVERY_S < idle_mode.DEFAULT_SLEEP_AFTER_S


def test_set_config_roundtrip_and_persists():
    assert idle_mode.set_config(enabled=False, sleep_after_s=600, animate_every_s=30) is True
    assert idle_mode.config() == (False, 600.0, 30.0)
    assert json.loads(idle_mode.IDLE_MODE_FILE.read_text()) == {
        "enabled": False, "sleep_after_s": 600.0, "animate_every_s": 30.0}


def test_set_config_rejects_nonpositive():
    assert idle_mode.set_config(enabled=True, sleep_after_s=0, animate_every_s=30) is False
    assert idle_mode.set_config(enabled=True, sleep_after_s=600, animate_every_s=-1) is False
    assert idle_mode.config() == (True, 900.0, 45.0)  # nothing persisted


def test_corrupt_file_falls_back_to_defaults():
    idle_mode.IDLE_MODE_FILE.write_text("{not json")
    assert idle_mode.config() == (True, 900.0, 45.0)


# ---- should_sleep --------------------------------------------------------

def test_should_sleep_after_window():
    assert idle_mode.should_sleep(idle_since_ts=100.0, now=100.0 + 901) is True
    assert idle_mode.should_sleep(idle_since_ts=100.0, now=100.0 + 899) is False


def test_should_sleep_never_when_disabled():
    idle_mode.set_config(enabled=False, sleep_after_s=900, animate_every_s=45)
    assert idle_mode.should_sleep(idle_since_ts=0.0, now=1_000_000) is False


def test_should_sleep_honours_explicit_override():
    assert idle_mode.should_sleep(0.0, 10.0, sleep_after=5.0) is True
    assert idle_mode.should_sleep(0.0, 3.0, sleep_after=5.0) is False


# ---- should_animate ------------------------------------------------------

def test_should_animate_on_interval():
    assert idle_mode.should_animate(last_anim_ts=0.0, now=45.0) is True
    assert idle_mode.should_animate(last_anim_ts=0.0, now=44.0) is False


# ---- pick_idle_animation -------------------------------------------------

def test_pick_is_from_available_pool():
    available = {"dance1", "curious1", "furious1", "scared1"}  # last two not in pool
    rng = random.Random(0)
    for _ in range(20):
        pick = idle_mode.pick_idle_animation(available, rng=rng)
        assert pick in {"dance1", "curious1"}


def test_pick_none_when_pool_absent():
    assert idle_mode.pick_idle_animation({"furious1", "scared1"}) is None
    assert idle_mode.pick_idle_animation([]) is None


# ---- next_action ---------------------------------------------------------

def test_next_action_enter_when_not_in_idle_mode():
    assert idle_mode.next_action(None, 0.0, 1234.0) == idle_mode.ACTION_ENTER


def test_next_action_sleep_takes_precedence_over_animate():
    # Past BOTH the animate cadence and the sleep window -> sleep wins.
    now = 1000.0
    assert idle_mode.next_action(
        idle_since=now - 901, last_anim_ts=now - 100, now=now
    ) == idle_mode.ACTION_SLEEP


def test_next_action_animate_on_cadence():
    now = 1000.0
    assert idle_mode.next_action(
        # default animate cadence is now 1 h; sleep window (15 min) not reached
        idle_since=now - 100, last_anim_ts=now - 3601, now=now
    ) == idle_mode.ACTION_ANIMATE


def test_next_action_wait_when_nothing_due():
    now = 1000.0
    assert idle_mode.next_action(
        idle_since=now - 100, last_anim_ts=now - 10, now=now
    ) == idle_mode.ACTION_WAIT


def test_next_action_never_sleeps_when_disabled():
    idle_mode.set_config(enabled=False, sleep_after_s=900, animate_every_s=45)
    now = 1_000_000.0
    # Even far past the window, disabled idle mode never escalates to sleep;
    # it still animates on cadence (a calm, awake-forever idle).
    assert idle_mode.next_action(
        idle_since=0.0, last_anim_ts=now - 45, now=now
    ) == idle_mode.ACTION_ANIMATE
