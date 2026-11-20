"""Issue #259 — guardian drives the listening antenna indicator.

Sleep and Statue: left antenna = wake word armed, right antenna = noise wake
armed, both down = not listening. Other modes: never parked down.
"""
from __future__ import annotations

import json

import pytest

from reachy_subconscious_expression_app.behaviours import antenna as antenna_mod
from reachy_subconscious_expression_app.behaviours import antenna_indicator as ai
from reachy_subconscious_expression_app.behaviours import sleep_lock
from reachy_subconscious_expression_app.core import live_contracts, user_settings
from reachy_subconscious_expression_app.audio import night_volume
from reachy_subconscious_expression_app.subconscious.state_machine import State
from tests.unit.guardian.test_noise_to_statue_63 import _guardian
from tests.unit.guardian.test_sleep_lock import env  # noqa: F401 — fixture

DOWN = [ai.RIGHT_DOWN, ai.LEFT_DOWN]
WAKE = [ai.RIGHT_DOWN, ai.LEFT_UP]
NOISE = [ai.RIGHT_UP, ai.LEFT_DOWN]
BOTH = [ai.RIGHT_UP, ai.LEFT_UP]


@pytest.fixture(autouse=True)
def _no_quiet_window(env):
    night_volume.STATE_FILE.write_text(json.dumps({"enabled": False}))
    return env


def _g(env, monkeypatch, present=None):
    g, hook, r, spawns = _guardian(env, monkeypatch)
    r.present = list(present) if present is not None else list(DOWN)
    r.get_present_antenna_joint_positions = lambda: list(r.present)
    orig_goto = r.goto_target

    def goto(*a, **k):
        orig_goto(*a, **k)
        if "antennas" in k and r.mode == "enabled":   # daemon honours targets
            r.present = list(k["antennas"])
    r.goto_target = goto

    def disable(ids=None):
        r.calls.append("disable_motors" if ids is None else "disable_antennas")
        if ids is None:
            r.mode = "disabled"                       # per-id torque: no mode change
    r.disable_motors = disable
    monkeypatch.setattr(ai, "_sleep", lambda s: None)
    return g, r


def _asleep(g):
    assert g.sleep(reason="voice")
    assert g.state.current == State.SLEEPING and not sleep_lock.is_locked()


def _statue(g):
    g._statue = True
    g.state.transition(State.IDLE, reason="test")


# ---- what counts as listening ----------------------------------------------

def test_noise_listening_only_in_unlocked_enabled_sleep(env, monkeypatch):
    g, _ = _g(env, monkeypatch)
    assert g._noise_wake_listening() is False          # awake
    _asleep(g)
    user_settings.set_value("noise_wake_enabled", True)
    assert g._noise_wake_listening() is True
    user_settings.set_value("noise_wake_enabled", False)
    assert g._noise_wake_listening() is False
    user_settings.set_value("noise_wake_enabled", True)
    sleep_lock.lock(reason="test")
    assert g._noise_wake_listening() is False
    sleep_lock.unlock()
    g._motor_estop.set()
    assert g._noise_wake_listening() is False
    g._motor_estop.clear()
    g._listener = None
    assert g._noise_wake_listening() is False


@pytest.mark.parametrize("wake,noise,expect", [
    (False, False, DOWN), (True, False, WAKE),
    (False, True, NOISE), (True, True, BOTH)])
def test_sleep_targets(env, monkeypatch, wake, noise, expect):
    g, _ = _g(env, monkeypatch)
    _asleep(g)
    user_settings.set_value("noise_wake_enabled", noise)
    g._listener._armed = wake
    assert g._indicator_mode() == "sleep"
    assert g._antenna_indicator_target() == pytest.approx(expect)


@pytest.mark.parametrize("wake,expect", [(True, WAKE), (False, DOWN)])
def test_statue_targets(env, monkeypatch, wake, expect):
    g, _ = _g(env, monkeypatch)
    _statue(g)
    g._listener._armed = wake
    assert g._indicator_mode() in ("statue", "statue_rest")
    # Noise wake only runs from Sleep, so the right antenna is down in Statue.
    assert g._noise_wake_listening() is False
    assert g._antenna_indicator_target() == pytest.approx(expect)


def test_awake_modes_have_no_indicator_target(env, monkeypatch):
    g, _ = _g(env, monkeypatch)
    assert g._indicator_mode() == "active"
    assert g._antenna_indicator_target() is None
    g._guard_mode_active = True
    assert g._indicator_mode() == "guard"
    assert g._antenna_indicator_target() is None
    g._guard_mode_active = False
    _statue(g)
    monkeypatch.setattr(g, "_chat_active", lambda: True)
    assert g._antenna_indicator_target() is None       # Statue chat = awake


# ---- the reconcile tick ------------------------------------------------------

def test_sleep_not_listening_parks_both_down_with_motors_resting(
        env, monkeypatch):
    g, r = _g(env, monkeypatch, present=BOTH)
    _asleep(g)
    user_settings.set_value("noise_wake_enabled", False)
    g._listener._armed = False
    r.calls.clear()
    r.mode = "disabled"
    assert g._antenna_indicator_tick(sync=True) is True
    i = r.calls.index("enable_motors")
    assert r.calls[i + 1] == "goto_target"
    assert r.last_goto[1]["antennas"] == pytest.approx(DOWN)
    assert r.last_goto[1]["body_yaw"] is None and "head" not in r.last_goto[1]
    assert "disable_motors" in r.calls[i + 2:]
    assert r.mode == "disabled"                         # Sleep stays de-energised
    assert "wake_up" not in r.calls and "goto_sleep" not in r.calls
    # reached: the next tick does nothing
    r.calls.clear()
    assert g._antenna_indicator_tick(sync=True) is False
    assert r.calls == []


def test_listening_toggle_while_asleep_moves_the_antenna(env, monkeypatch):
    g, r = _g(env, monkeypatch, present=DOWN)
    _asleep(g)
    user_settings.set_value("noise_wake_enabled", False)
    g._listener._armed = True
    r.mode = "disabled"
    assert g._antenna_indicator_tick(sync=True) is True
    assert r.present == pytest.approx(WAKE)
    user_settings.set_value("noise_wake_enabled", True)
    assert g._antenna_indicator_tick(sync=True) is True
    assert r.present == pytest.approx(BOTH)
    g._listener._armed = False
    assert g._antenna_indicator_tick(sync=True) is True
    assert r.present == pytest.approx(NOISE)


def test_published_state_carries_listening_and_indicator(env, monkeypatch):
    g, r = _g(env, monkeypatch, present=DOWN)
    _asleep(g)
    user_settings.set_value("noise_wake_enabled", True)
    g._listener._armed = True
    r.mode = "disabled"
    g._antenna_indicator_tick(sync=True)
    st = live_contracts.read_guardian_state()
    assert st["noise_wake_listening"] is True
    assert st["wake_word_armed"] is True
    assert st["antenna_indicator"]["left"] == "up"
    assert st["antenna_indicator"]["right"] == "up"


def test_motor_writes_of_the_subconscious_pause_during_a_move(
        env, monkeypatch):
    g, r = _g(env, monkeypatch, present=BOTH)
    _statue(g)
    g._listener._armed = False
    r.mode = "enabled"
    seen = []
    orig = r.goto_target

    def goto(*a, **k):
        seen.append(g._antenna_indicator_busy)
        orig(*a, **k)
    r.goto_target = goto
    assert g._antenna_indicator_tick(sync=True) is True
    assert seen == [True] and g._antenna_indicator_busy is False
    # motors were on (Statue standing): only antenna torque is cut after
    assert r.calls[-1] == "disable_antennas"
    assert r.mode == "enabled"


@pytest.mark.parametrize("block", ["estop", "writes_off", "guard", "awake"])
def test_no_motor_writes_when_blocked(env, monkeypatch, block):
    g, r = _g(env, monkeypatch, present=BOTH)
    if block != "awake":
        _asleep(g)
    g._listener._armed = False
    r.mode = "disabled"
    if block == "estop":
        g._motor_estop.set()
    elif block == "writes_off":
        monkeypatch.setattr(antenna_mod, "allow_writes", lambda: False)
    elif block == "guard":
        g._guard_mode_active = True
    r.calls.clear()
    assert g._antenna_indicator_tick(sync=True) is False
    assert r.calls == []


def test_unknown_daemon_mode_does_not_energise(env, monkeypatch):
    g, r = _g(env, monkeypatch, present=BOTH)
    _asleep(g)
    g._listener._armed = False
    r.mode = None
    r.calls.clear()
    assert g._antenna_indicator_tick(sync=True) is False
    assert "enable_motors" not in r.calls


def test_main_loop_tick_never_raises(env, monkeypatch):
    g, r = _g(env, monkeypatch)
    _asleep(g)

    def boom():
        raise RuntimeError("no daemon")
    r.get_present_antenna_joint_positions = boom
    g._antenna_indicator_tick(sync=True)               # must not raise
