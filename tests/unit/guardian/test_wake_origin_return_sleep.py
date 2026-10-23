"""Return-to-sleep after a noise wake: origin, timers, Statue included.

Live 2026-10-24: Statue skipped the inactivity timer forever after
``noise_to_statue``. A false wave then started a chat. Wanted: aggressive
timeout when the origin is noise (default 45 s), the existing idle sleep
window (default 300 s) for a wake word / explicit Wake, upgrade on a real
chat turn or wake word, silent unlocked sleep, origin on /state.
"""

from __future__ import annotations

import logging

import pytest

from reachy_subconscious_expression_app.behaviours import autosleep, idle_mode
from reachy_subconscious_expression_app.core import live_contracts, user_settings
from reachy_subconscious_expression_app.core.queue import DesiresQueue
from reachy_subconscious_expression_app.guardian import orchestrator as orch
from reachy_subconscious_expression_app.guardian.orchestrator import Guardian
from reachy_subconscious_expression_app.subconscious.state_machine import (
    State,
    StateMachine,
)
from reachy_subconscious_expression_app.webui import server
from tests.unit.guardian.test_wave_wiring import _Hook, _Reachy


class _StubListener:
    def __init__(self, *a, **k):
        self._armed = True
        self.models_wanted = True

    def start(self): pass
    def stop(self): pass
    def is_armed(self): return self._armed
    def pause(self): self._armed = False
    def resume(self): self._armed = True
    def load_models(self): self.models_wanted = True
    def unload_models(self): self.models_wanted = False


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_GUARDIAN_STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setenv("REACHY_GUARDIAN_REQUEST_FILE", str(tmp_path / "request.txt"))
    monkeypatch.setenv("REACHY_CONV_PIDFILE", str(tmp_path / "conv.pid"))
    monkeypatch.setenv("REACHY_MOTOR_STATE_FILE", str(tmp_path / "motor_state.json"))
    monkeypatch.setattr(orch, "ACTIVITY_FILE", tmp_path / "activity.ts")
    monkeypatch.setattr(idle_mode, "enabled", lambda: False)
    monkeypatch.setattr(autosleep, "enabled", lambda: True)
    yield tmp_path


def _guardian(env, state=State.IDLE):
    g = Guardian(state=StateMachine(initial=state),
                 queue=DesiresQueue(path=env / "desires.jsonl"),
                 conscious=_Hook(), reachy=_Reachy(),
                 t_idle_sleep_s=300.0)
    g._listener = _StubListener()
    g._restore_volume_on_wake = lambda **_k: None
    g._spawn_subconscious = lambda: None
    g._stop_subconscious = lambda: None
    g._ensure_torque_off = lambda *a, **k: None
    g._apply_statue_peek = lambda: True
    g._enqueue_look_ahead = lambda: None
    g._enqueue_wake_ack_flick = lambda: None
    g._enqueue_greet_desire = lambda **k: None
    g._start_conversation = lambda **k: None
    g._stop_conversation = lambda **k: None
    g._prepare_vision_budget = lambda: None
    g._prepare_wakeword_budget = lambda: None
    g._arm_wake_word = lambda: None
    g._disarm_wake_word = lambda: None
    g._clear_sleep_sensitivity = lambda: None
    g._engage_sleep_sensitivity = lambda: None
    g._amp_remember = lambda: None
    g._start_volume_fade_to_silence = lambda: None
    g._amp_down_for_sleep = lambda: None
    g._cancel_look_at = lambda *_a: None
    g._drop_statue = lambda *_a: None
    g._publish_state = lambda *a, **k: None
    return g


def _drive_inactivity(g, monkeypatch, ticks=4):
    n = {"i": 0}

    def wait(_t):
        n["i"] += 1
        return n["i"] >= ticks

    monkeypatch.setattr(g._stop, "wait", wait)
    monkeypatch.setattr(g._stop, "is_set", lambda: n["i"] >= ticks)
    g._inactivity_loop()


def _capture_sleep(g, monkeypatch):
    slept: list[tuple] = []

    def _sleep(reason="manual", lock=None):
        slept.append((reason, lock))
        return True

    monkeypatch.setattr(g, "sleep", _sleep)
    return slept


def test_noise_to_statue_records_noise_origin(env):
    g = _guardian(env, State.SLEEPING)
    assert g.noise_to_statue("noise") is True
    assert g.wake_origin == "noise"
    assert g._return_to_sleep_s() == 45.0


def test_wake_word_from_sleep_records_origin_and_uses_idle_window(env):
    g = _guardian(env, State.SLEEPING)
    assert g.wake(reason="wakeword:okay_nabu", start_conversation=False)
    assert g.wake_origin == "wake_word"
    assert g._return_to_sleep_s() == 300.0


def test_web_ui_wake_uses_idle_window(env):
    g = _guardian(env, State.SLEEPING)
    assert g.wake(reason="request:webui", start_conversation=False, deliberate=True)
    assert g.wake_origin == "web_ui"
    assert g._return_to_sleep_s() == 300.0


def test_noise_wake_no_engagement_sleeps_at_45s(env, monkeypatch):
    g = _guardian(env, State.SLEEPING)
    assert g.noise_to_statue("noise") is True
    assert g._statue
    slept = _capture_sleep(g, monkeypatch)
    monkeypatch.setattr(g, "last_user_event_age", lambda: 46.0)
    _drive_inactivity(g, monkeypatch)
    assert slept, "Statue after a noise wake must sleep at 45 s"
    assert slept[0][1] is False


def test_noise_wake_then_chat_turn_uses_300s(env, monkeypatch):
    g = _guardian(env, State.SLEEPING)
    g.noise_to_statue("noise")
    g.note_engagement("chat")
    assert g._return_to_sleep_s() == 300.0
    slept = _capture_sleep(g, monkeypatch)
    monkeypatch.setattr(g, "last_user_event_age", lambda: 46.0)
    _drive_inactivity(g, monkeypatch)
    assert slept == []
    monkeypatch.setattr(g, "last_user_event_age", lambda: 301.0)
    _drive_inactivity(g, monkeypatch)
    assert slept, "after a real chat turn the longer idle window applies"


def test_wake_word_uses_300s(env, monkeypatch):
    g = _guardian(env, State.SLEEPING)
    g.wake(reason="wakeword:okay_nabu", start_conversation=False)
    slept = _capture_sleep(g, monkeypatch)
    monkeypatch.setattr(g, "last_user_event_age", lambda: 46.0)
    _drive_inactivity(g, monkeypatch)
    assert slept == []
    monkeypatch.setattr(g, "last_user_event_age", lambda: 301.0)
    _drive_inactivity(g, monkeypatch)
    assert slept


def test_statue_no_longer_waits_indefinitely(env, monkeypatch):
    g = _guardian(env)
    g._wait_in_statue = True
    g._record_wake_origin("noise:noise")
    g._enter_statue("noise:noise")
    slept = _capture_sleep(g, monkeypatch)
    monkeypatch.setattr(g, "last_user_event_age", lambda: 1e9)
    _drive_inactivity(g, monkeypatch)
    assert slept, "Statue must not skip the return-to-sleep timer"


def test_timer_resets_on_chat_turn(env, monkeypatch):
    g = _guardian(env, State.SLEEPING)
    g.noise_to_statue("noise")
    ages = {"v": 40.0}
    monkeypatch.setattr(g, "last_user_event_age", lambda: ages["v"])
    slept = _capture_sleep(g, monkeypatch)
    _drive_inactivity(g, monkeypatch)
    assert slept == []
    g.note_engagement("chat")
    ages["v"] = 1.0
    _drive_inactivity(g, monkeypatch)
    assert slept == []
    assert g._return_to_sleep_s() == 300.0
    ages["v"] = 46.0
    _drive_inactivity(g, monkeypatch)
    assert slept == [], "a chat turn must reset the countdown (still under 300 s)"


def test_wave_after_noise_keeps_short_timer(env):
    g = _guardian(env, State.SLEEPING)
    g.noise_to_statue("noise")
    g._wave_start_chat_locked()
    assert g.wake_origin == "noise"
    assert g._return_to_sleep_s() == 45.0


def test_wake_word_while_awake_upgrades_noise_timer(env):
    g = _guardian(env, State.SLEEPING)
    g.noise_to_statue("noise")
    g._on_wake_event("okay_nabu", 0.95)
    assert g._return_to_sleep_s() == 300.0


def test_timeout_sleep_logs_origin_and_idle_seconds(env, monkeypatch, caplog):
    g = _guardian(env, State.SLEEPING)
    g.noise_to_statue("noise")
    _capture_sleep(g, monkeypatch)
    monkeypatch.setattr(g, "last_user_event_age", lambda: 47.5)
    with caplog.at_level(logging.INFO):
        _drive_inactivity(g, monkeypatch)
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "noise" in text and "47.5" in text


def test_noise_wake_return_s_is_voice_settable_and_clamped():
    assert user_settings.set_value("noise_wake_return_s", 10) == 15.0
    assert user_settings.set_value("noise_wake_return_s", 9999) == 600.0
    assert user_settings.set_value("noise_wake_return_s", 90) == 90.0
    g = Guardian.__new__(Guardian)
    g.t_idle_sleep_s = 300.0
    g._wake_origin = "noise"
    g._wake_return_upgraded = False
    assert g._return_to_sleep_s() == 90.0


def test_state_exposes_wake_origin(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_GUARDIAN_STATE_FILE", str(tmp_path / "g.json"))
    live_contracts.write_guardian_state(
        "IDLE", wake_word_armed=True, wake_origin="noise")
    snap = live_contracts.read_guardian_state()
    assert snap["wake_origin"] == "noise"
    g = server._state_guardian()
    assert g["wake_origin"] == "noise"


def test_mic_level_does_not_reset_or_upgrade(env, monkeypatch):
    g = _guardian(env, State.SLEEPING)
    g.noise_to_statue("noise")
    g._on_noise_sample(0.9)
    assert g.wake_origin == "noise"
    assert g._return_to_sleep_s() == 45.0
