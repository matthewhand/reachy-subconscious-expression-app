"""Issue #63 — sustained noise moves unlocked Sleep to a RESTED Statue.

Never energises the motors, never starts a chat, never plays audio."""
from __future__ import annotations

import json
import time

import pytest

from reachy_subconscious_expression_app.audio import sleep_amp
from reachy_subconscious_expression_app.behaviours import estop_latch, sleep_lock
from reachy_subconscious_expression_app.core import user_settings
from reachy_subconscious_expression_app.core.queue import DesiresQueue
from reachy_subconscious_expression_app.audio import night_volume
from reachy_subconscious_expression_app.guardian import noise_wake
from reachy_subconscious_expression_app.guardian import orchestrator as orch
from reachy_subconscious_expression_app.guardian.noise_wake import (
    NoiseWakeConfig, NoiseWakePolicy, read_ambient)
from reachy_subconscious_expression_app.guardian.orchestrator import Guardian
from reachy_subconscious_expression_app.subconscious.state_machine import (
    State, StateMachine)
from tests.unit.guardian.test_sleep_lock import (  # noqa: F401 — fixture
    _DaemonReachy, _FakeMixer, _FakeVolume, _StubListener, env)
from tests.unit.guardian.test_unlocked_boot_59 import _RestingSvc
from tests.unit.guardian.test_wave_wiring import _Hook


@pytest.fixture(autouse=True)
def _no_quiet_window(env):
    """Plain voice sleep + noise-to-Statue (issues #62/#63): assume no sleep
    lock — the scheduled scope outside its quiet window (no schedule set)."""
    night_volume.STATE_FILE.write_text(json.dumps({"enabled": False}))
    return env


# ---- pure policy ---------------------------------------------------------------

class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _policy(amb=0.003, **kw):
    cfg = NoiseWakeConfig(min_s=2.0, ratio=3.0, floor=0.02, cooldown_s=60.0,
                          gap_s=0.6, grace_s=20.0, stale_s=30.0)
    for k, v in kw.items():
        setattr(cfg, k, v)
    clk = _Clock()
    return NoiseWakePolicy(cfg, ambient_fn=lambda: amb, clock=clk), clk


def _run(pol, clk, level, seconds, step=0.03):
    fired = False
    end = clk.t + seconds
    while clk.t < end:
        clk.t += step
        fired = pol.feed(level, asleep_for_s=999) or fired
    return fired


def test_sustained_loud_noise_fires_once():
    pol, clk = _policy()
    assert _run(pol, clk, 0.08, 3.0) is True


def test_short_click_does_not_fire():
    pol, clk = _policy()
    assert _run(pol, clk, 0.5, 0.5) is False
    assert _run(pol, clk, 0.001, 3.0) is False


def test_quiet_room_floor_blocks_tiny_sounds():
    pol, clk = _policy(amb=0.0005)      # ratio*amb = 0.0015 < floor
    assert _run(pol, clk, 0.012, 10.0) is False
    assert _run(pol, clk, 0.03, 3.0) is True


def test_must_exceed_ratio_over_ambient():
    pol, clk = _policy(amb=0.05)        # threshold 0.15
    assert _run(pol, clk, 0.1, 10.0) is False
    assert _run(pol, clk, 0.2, 3.0) is True


def test_short_dips_keep_the_run_alive_but_long_gaps_reset_it():
    pol, clk = _policy()
    fired = False
    for _ in range(4):                   # 0.9 s on / 0.3 s off, speech-like
        fired |= _run(pol, clk, 0.08, 0.9)
        fired |= _run(pol, clk, 0.0, 0.3)
    assert fired is True
    pol, clk = _policy()
    for _ in range(4):                   # 1.2 s on / 1.5 s off: never sustained
        assert _run(pol, clk, 0.08, 1.2) is False
        assert _run(pol, clk, 0.0, 1.5) is False


def test_cooldown_blocks_a_second_trigger_then_allows_it():
    pol, clk = _policy()
    assert _run(pol, clk, 0.08, 3.0) is True
    assert _run(pol, clk, 0.08, 30.0) is False
    clk.t += 40
    assert _run(pol, clk, 0.08, 3.0) is True


def test_grace_after_falling_asleep_ignores_the_goodbye():
    pol, clk = _policy()
    assert not any(pol.feed(0.5, asleep_for_s=5.0, now=clk.t + i * 0.1)
                   for i in range(100))


def test_missing_or_stale_ambient_uses_fallback_not_crash(tmp_path):
    assert read_ambient(tmp_path / "nope.json") is None
    f = tmp_path / "amb.json"
    f.write_text(json.dumps({"ts": time.time() - 500, "rms_5min_avg": 0.4}))
    assert read_ambient(f) is None
    f.write_text(json.dumps({"ts": time.time(), "rms_5min_avg": 0.01,
                             "rms_30min_avg": 0.02}))
    assert read_ambient(f) == pytest.approx(0.02)
    f.write_text(json.dumps({"ts": time.time(), "rms_5min_avg": 0.4,
                             "suppressed": True}))
    assert read_ambient(f) is None
    pol, clk = _policy(amb=None)
    assert pol.baseline(clk.t) == noise_wake.FALLBACK_BASELINE


def test_sensitivity_user_setting_changes_the_threshold():
    pol, clk = _policy(amb=0.02)
    base = pol.threshold(clk.t)
    user_settings.set_value("noise_wake_sensitivity", "high")
    assert pol.threshold(clk.t) < base
    user_settings.set_value("noise_wake_sensitivity", "low")
    assert pol.threshold(clk.t) > base


def test_env_knobs_parse_and_clamp(monkeypatch):
    monkeypatch.setenv("REACHY_NOISE_WAKE_MIN_S", "4")
    monkeypatch.setenv("REACHY_NOISE_WAKE_RATIO", "banana")
    monkeypatch.setenv("REACHY_NOISE_WAKE_COOLDOWN_S", "999999")
    c = NoiseWakeConfig.from_env()
    assert c.min_s == 4.0 and c.ratio == 3.0 and c.cooldown_s == 3600.0
    monkeypatch.setenv("REACHY_NOISE_WAKE", "off")
    assert noise_wake.user_enabled() is False
    user_settings.set_value("noise_wake_enabled", True)     # voice wins
    assert noise_wake.user_enabled() is True


# ---- guardian ------------------------------------------------------------------

def _guardian(env, monkeypatch, *, daemon="disabled"):
    monkeypatch.setattr(orch, "WakeWordListener", _StubListener)
    hook = _Hook()
    r = _DaemonReachy(mode=daemon)
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=DesiresQueue(path=env / "desires.jsonl"),
                 conscious=hook, volume=_FakeVolume(), reachy=r,
                 amp=sleep_amp.SleepAmp(runner=_FakeMixer()))
    monkeypatch.setattr(g, "_daemon_motor_mode", lambda: r.mode)
    spawns: list[bool] = []
    monkeypatch.setattr(g, "_spawn_subconscious",
                        lambda: spawns.append(g._take_boot_rest()))
    monkeypatch.setattr(g, "_stop_subconscious", lambda: None)
    g._listener = _StubListener()
    g._enqueue_look_ahead = lambda: None
    g._restore_volume_on_wake = lambda **_k: spawns.append("VOLUME")
    return g, hook, r, spawns


def _asleep(g):
    assert g.sleep(reason="voice")           # plain voice sleep: no lock
    assert g.state.current == State.SLEEPING
    assert not sleep_lock.is_locked()


def test_noise_moves_unlocked_sleep_to_rested_statue(env, monkeypatch):
    g, hook, r, spawns = _guardian(env, monkeypatch)
    _asleep(g)
    assert g.noise_to_statue("noise") is True
    assert g.state.current == State.IDLE and g._statue and g._wait_in_statue
    assert spawns == [True]                    # subconscious starts RESTING
    assert "VOLUME" not in spawns              # no volume restore / audio
    assert "start" not in hook.events          # no chat
    assert g.queue.depth() == 0                # no greeting / flick desire
    # Issue #89 — peek briefly enables torque, then disables. Motors stay off.
    assert "wake_up" not in r.calls
    assert "enable_motors" in r.calls and "goto_target" in r.calls
    assert r.calls.index("enable_motors") < r.calls.index("goto_target")
    assert r.mode == "disabled"                # motors end off
    assert g._wake_word_allowed()              # wake word can stand it up


def test_noise_never_acts_when_locked_estopped_or_awake(env, monkeypatch):
    g, hook, r, spawns = _guardian(env, monkeypatch)
    _asleep(g)
    sleep_lock.lock(reason="test")              # lock is independent of Sleep rest
    assert sleep_lock.is_locked()
    assert g.noise_to_statue() is False and g.state.current == State.SLEEPING
    sleep_lock.unlock()
    estop_latch.latch(reason="test")
    g._motor_estop.set()
    assert g.noise_to_statue() is False
    g._motor_estop.clear()
    estop_latch.clear(reason="test")
    g._guard_mode_active = True
    assert g.noise_to_statue() is False
    g._guard_mode_active = False
    assert spawns == []


def test_noise_sample_path_triggers_only_when_sustained_and_allowed(
        env, monkeypatch):
    g, hook, r, spawns = _guardian(env, monkeypatch)
    _asleep(g)
    clk = _Clock()
    g._noise_policy = NoiseWakePolicy(
        NoiseWakeConfig(min_s=0.2, cooldown_s=5, grace_s=0.0, gap_s=0.1),
        ambient_fn=lambda: 0.003, clock=clk)
    monkeypatch.setattr(g, "_noise_wake_worker",
                        lambda reason: spawns.append("NOISE"))
    for _ in range(30):
        clk.t += 0.03
        g._on_noise_sample(0.1)
    time.sleep(0.2)                            # worker thread
    assert spawns.count("NOISE") == 1
    # locked: the very same noise is ignored
    g._noise_busy.clear()
    g._noise_policy.reset()
    g._noise_policy._last_fire = None
    sleep_lock.lock(reason="test")
    for _ in range(30):
        clk.t += 0.03
        g._on_noise_sample(0.1)
    time.sleep(0.2)
    assert spawns.count("NOISE") == 1


def test_noise_wake_off_user_setting_disables_it(env, monkeypatch):
    g, *_ = _guardian(env, monkeypatch)
    _asleep(g)
    user_settings.set_value("noise_wake_enabled", False)
    assert g._noise_wake_blocked() is True
    user_settings.set_value("noise_wake_enabled", True)
    assert g._noise_wake_blocked() is False


def test_wake_word_after_noise_statue_energises_and_chats(env, monkeypatch):
    g, hook, r, spawns = _guardian(env, monkeypatch)
    _asleep(g)
    g.noise_to_statue()
    svc = _RestingSvc(r)
    g._subconscious = svc
    g._on_wake_event("hey_luna", 0.9)
    assert svc.energize >= 1 and "start" in hook.events


def test_listener_taps_are_attached(env, monkeypatch):
    g, *_ = _guardian(env, monkeypatch)
    g._attach_listener_taps()
    assert g._listener.noise_tap == g._on_noise_sample


def test_noise_wake_restarts_idle_clock_before_the_peek(env, monkeypatch):
    """A noise wake must restart the return-to-sleep clock the moment it
    leaves SLEEPING. Live 2026-10-27 18:28: the inactivity loop ticked while
    the Statue peek was easing, read the hours-old activity stamp
    (idle=5721 s) and sent it straight back to sleep 0.6 s later."""
    import os
    g, hook, r, spawns = _guardian(env, monkeypatch)
    _asleep(g)
    monkeypatch.setattr(g, "_return_to_sleep_s", lambda: 60.0)
    monkeypatch.setattr(g, "_turn_blocks_sleep", lambda: False)
    orch.ACTIVITY_FILE.parent.mkdir(parents=True, exist_ok=True)
    orch.ACTIVITY_FILE.touch()
    stale = time.time() - 5721
    os.utime(orch.ACTIVITY_FILE, (stale, stale))
    assert g._timeout_sleep_reason(absent=None) == "return-to-sleep"
    seen: list[object] = []
    peek = g._apply_statue_peek

    def _peek_with_loop_tick():
        # The inactivity loop evaluating mid-peek (state already IDLE).
        seen.append(g._timeout_sleep_reason(absent=None))
        return peek()

    monkeypatch.setattr(g, "_apply_statue_peek", _peek_with_loop_tick)
    assert g.noise_to_statue("noise") is True
    assert seen == [None]
    assert g.last_user_event_age() < 5.0
