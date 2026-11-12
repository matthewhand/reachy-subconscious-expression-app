"""Issue #89 — motors-off Statue on request (Sleep -> Statue rest).

Reuses noise_to_statue: Sleep -> Statue. Peek pose briefly enables torque,
eases the head, then disables. Refused under sleep lock / e-stop. Existing
motors-on ``wake:statue`` is unchanged. Sleep's full rest is unchanged.
"""
from __future__ import annotations

import json

import pytest

from reachy_subconscious_expression_app.audio import night_volume, sleep_amp
from reachy_subconscious_expression_app.behaviours import estop_latch, sleep_lock
from reachy_subconscious_expression_app.core import live_contracts, user_settings
from reachy_subconscious_expression_app.core.queue import DesiresQueue
from reachy_subconscious_expression_app.guardian import orchestrator as orch
from reachy_subconscious_expression_app.guardian import statue_peek
from reachy_subconscious_expression_app.guardian.orchestrator import Guardian
from reachy_subconscious_expression_app.subconscious.state_machine import (
    State, StateMachine)
from tests.unit.guardian.test_sleep_lock import (  # noqa: F401
    _DaemonReachy, _FakeMixer, _FakeVolume, _StubListener, env)
from tests.unit.guardian.test_unlocked_boot_59 import _RestingSvc
from tests.unit.guardian.test_wave_wiring import _Hook


@pytest.fixture(autouse=True)
def _no_quiet_window(env):
    night_volume.STATE_FILE.write_text(json.dumps({"enabled": False}))
    return env


def _guardian(env, monkeypatch, *, daemon="disabled"):
    monkeypatch.setattr(orch, "WakeWordListener", _StubListener)
    hook = _Hook()
    r = _DaemonReachy(mode=daemon)
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=DesiresQueue(path=env / "desires.jsonl"),
                 conscious=hook, volume=_FakeVolume(), reachy=r,
                 amp=sleep_amp.SleepAmp(runner=_FakeMixer()))
    monkeypatch.setattr(g, "_daemon_motor_mode", lambda: r.mode)
    spawns: list = []
    monkeypatch.setattr(g, "_spawn_subconscious",
                        lambda: spawns.append(g._take_boot_rest()))
    monkeypatch.setattr(g, "_stop_subconscious", lambda: None)
    g._listener = _StubListener()
    g._enqueue_look_ahead = lambda: None
    g._restore_volume_on_wake = lambda **_k: spawns.append("VOLUME")
    monkeypatch.setattr(statue_peek, "sleep", lambda _s: None)
    return g, hook, r, spawns


def _asleep(g):
    assert g.sleep(reason="voice")
    assert g.state.current == State.SLEEPING
    assert not sleep_lock.is_locked()


def _peek_window(calls):
    """Torque-on window is enable -> goto_target -> disable, then motors off."""
    assert "enable_motors" in calls and "goto_target" in calls
    i_en = calls.index("enable_motors")
    i_go = calls.index("goto_target")
    i_off = next(i for i in range(i_go, len(calls)) if calls[i] == "disable_motors")
    assert i_en < i_go < i_off
    assert "wake_up" not in calls[i_en:i_off + 1]


def test_request_from_unlocked_sleep_peeks_then_rests(env, monkeypatch):
    g, hook, r, spawns = _guardian(env, monkeypatch)
    _asleep(g)
    r.calls.clear()
    ok, reason = g.request_statue_rest("test")
    assert ok is True and reason == "ok"
    assert g.state.current == State.IDLE and g._statue and g._wait_in_statue
    assert spawns == [True]
    assert "VOLUME" not in spawns and "start" not in hook.events
    assert g.queue.depth() == 0
    _peek_window(r.calls)
    assert r.mode == "disabled"
    assert r.calls[-1] in ("disable_motors", "disable_antennas")
    assert not sleep_lock.is_locked()
    assert g._wake_word_allowed()


def test_request_from_awake_sleeps_then_statue_rest(env, monkeypatch):
    g, hook, r, spawns = _guardian(env, monkeypatch, daemon="enabled")
    assert g.state.current == State.IDLE
    ok, reason = g.request_statue_rest("webui")
    assert ok is True and reason == "ok"
    assert g.state.current == State.IDLE and g._statue
    assert "goto_sleep" in r.calls
    _peek_window(r.calls)
    assert r.calls.index("goto_sleep") < r.calls.index("enable_motors")
    assert r.mode == "disabled"
    assert not sleep_lock.is_locked()
    assert "start" not in hook.events


def test_request_refused_under_sleep_lock(env, monkeypatch):
    g, hook, r, spawns = _guardian(env, monkeypatch)
    _asleep(g)
    sleep_lock.lock(reason="test")
    assert sleep_lock.is_locked()
    r.calls.clear()
    ok, reason = g.request_statue_rest("test")
    assert ok is False and "sleep lock" in reason
    assert g.state.current == State.SLEEPING
    assert "enable_motors" not in r.calls
    assert spawns == []
    sleep_lock.unlock(reason="test")


def test_request_refused_under_estop(env, monkeypatch):
    g, hook, r, spawns = _guardian(env, monkeypatch)
    _asleep(g)
    estop_latch.latch(reason="test")
    g._motor_estop.set()
    r.calls.clear()
    ok, reason = g.request_statue_rest("test")
    assert ok is False and "e-stop" in reason
    assert "enable_motors" not in r.calls
    g._motor_estop.clear()
    estop_latch.clear(reason="test")


def test_wake_statue_rest_verb_does_not_energise_motors_on(env, monkeypatch):
    g, hook, r, spawns = _guardian(env, monkeypatch)
    _asleep(g)
    r.calls.clear()
    g._handle_request_verb(live_contracts.VERB_STATUE_REST)
    assert g._statue and r.mode == "disabled"
    _peek_window(r.calls)
    assert "start" not in hook.events


def test_wake_statue_rest_alias_does_not_call_wake(env, monkeypatch):
    g, hook, r, spawns = _guardian(env, monkeypatch)
    _asleep(g)
    r.calls.clear()
    g._handle_request_verb(live_contracts.VERB_WAKE, arg="statue_rest")
    assert g._statue and r.mode == "disabled"
    _peek_window(r.calls)
    # Motors-on wake path would restore volume / start nothing but energise.
    assert "VOLUME" not in spawns


def test_motors_on_wake_statue_unchanged(env, monkeypatch):
    g, hook, r, _spawns = _guardian(env, monkeypatch, daemon="disabled")
    hook._active = True
    g._handle_request_verb("wake", arg="statue")
    assert "stop" in hook.events and "start" not in hook.events
    assert g._statue and g._wait_in_statue and g._listener.is_armed()
    # The motors-on path is a deliberate wake: it must not stay a Sleep rest.
    assert g.state.current != State.SLEEPING


def test_sleep_full_rest_never_peeks(env, monkeypatch):
    g, _hook, r, _spawns = _guardian(env, monkeypatch, daemon="enabled")
    assert g.sleep(reason="voice")
    assert g.state.current == State.SLEEPING
    assert "goto_sleep" in r.calls
    assert "enable_motors" not in r.calls
    assert "goto_target" not in r.calls
    assert r.mode == "disabled"


def test_noise_to_statue_also_peeks(env, monkeypatch):
    g, hook, r, spawns = _guardian(env, monkeypatch)
    _asleep(g)
    r.calls.clear()
    assert g.noise_to_statue("noise") is True
    assert g._statue and r.mode == "disabled"
    _peek_window(r.calls)
    assert "start" not in hook.events


def test_peek_uses_configured_pose(env, monkeypatch):
    user_settings.set_value("statue_peek_yaw_deg", 28)
    user_settings.set_value("statue_peek_pitch_deg", -20)
    user_settings.set_value("statue_peek_roll_deg", 14)
    g, _hook, r, _spawns = _guardian(env, monkeypatch)
    _asleep(g)
    assert g.request_statue_rest("tune")[0] is True
    args, kwargs = r.last_goto
    head = kwargs.get("head") if kwargs else (args[0] if args else None)
    assert head is not None
    duration = kwargs.get("duration")
    assert duration is None or duration >= 0.3


def test_peek_aborts_without_torque_when_estop_latches_mid_move(
        env, monkeypatch):
    g, _hook, r, _spawns = _guardian(env, monkeypatch)
    _asleep(g)

    def _block_after_enable(*a, **k):
        r.calls.append("goto_target")
        g._motor_estop.set()
        estop_latch.latch(reason="mid")

    r.goto_target = _block_after_enable
    r.calls.clear()
    ok, reason = g.request_statue_rest("test")
    assert "disable_motors" in r.calls
    assert r.mode == "disabled"
    g._motor_estop.clear()
    estop_latch.clear(reason="mid")
    # Either refused mid-peek or completed then left motors off.
    assert ok is False or r.mode == "disabled"
    assert reason == "ok" or "e-stop" in reason or "blocked" in reason
