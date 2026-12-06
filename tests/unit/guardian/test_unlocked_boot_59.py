"""Issue #59 — unlocked boot listens with the motors off.

With the daemon started ``--no-wake-up-on-start`` (motors ``disabled``), an
unlocked Statue / Sleep boot must start the subconscious RESTING (no
enable_motors / wake_up / boot flick). The wake word or a wave then energises
the motors and stands Reachy up into chat. The persisted e-stop still wins.
"""

from __future__ import annotations

import json
import time

import pytest

from reachy_subconscious_expression_app.behaviours import estop_latch, sleep_lock
from reachy_subconscious_expression_app.core import live_contracts
from reachy_subconscious_expression_app.core.queue import DesiresQueue
from reachy_subconscious_expression_app.guard import boot
from reachy_subconscious_expression_app.guardian import orchestrator as orch
from reachy_subconscious_expression_app.guardian.orchestrator import Guardian
from reachy_subconscious_expression_app.audio import night_volume, sleep_amp
from reachy_subconscious_expression_app.subconscious import motor_state
from reachy_subconscious_expression_app.subconscious.state_machine import (
    State,
    StateMachine,
)
from tests.unit.guardian.test_sleep_lock import (  # noqa: F401 — fixture
    _DaemonReachy,
    _FakeMixer,
    _FakeVolume,
    _StubListener,
    env,
)
from tests.unit.guardian.test_wave_wiring import _Hook


@pytest.fixture(autouse=True)
def _no_quiet_window(env):
    """Unlocked-boot behaviour (issue #59): assume no sleep lock, i.e. the
    scheduled scope outside its quiet window (the no-schedule default)."""
    night_volume.STATE_FILE.write_text(json.dumps({"enabled": False}))
    return env


class _RestingSvc:
    """Subconscious double that started resting; a request_energize stands it
    up (what the real motor loop's _wake_motors does)."""

    def __init__(self, reachy):
        self.motors_resting = True
        self.statue_rested = True
        self.reachy = reachy
        self.energize = 0

    def request_energize(self):
        self.energize += 1
        self.reachy.enable_motors()
        self.reachy.wake_up()
        self.motors_resting = False

    def request_kill_motors(self):
        pass

    def clear_estop(self):
        pass


def _boot(env, monkeypatch, mode, daemon_mode, *, voice_process=None):
    boot.set_mode(mode)
    monkeypatch.setattr(orch, "WakeWordListener", _StubListener)
    hook = _Hook()
    r = _DaemonReachy(mode=daemon_mode)
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=DesiresQueue(path=env / "desires.jsonl"),
                 conscious=hook, volume=_FakeVolume(), reachy=r,
                 amp=sleep_amp.SleepAmp(runner=_FakeMixer()))
    if voice_process is not None:
        g._listener_factory = voice_process.listener_factory
    monkeypatch.setattr(g, "_daemon_motor_mode", lambda: r.mode)
    spawns: list[bool] = []
    monkeypatch.setattr(g, "_spawn_subconscious",
                        lambda: spawns.append(g._take_boot_rest()))
    for name in ("_inactivity_loop",
                 "_request_poll_loop", "_wave_loop", "_active_mode_loop",
                 "_subconscious_supervisor_loop", "_agent_run_watcher_loop",
                 "_boot_into_sleep", "_boot_into_guard"):
        monkeypatch.setattr(g, name, lambda: None)
    orig_publish = g._publish_state

    def _spy(*a, **k):
        orig_publish(*a, **k)
        g._stop.set()

    monkeypatch.setattr(g, "_publish_state", _spy)
    assert g.run() == 0
    monkeypatch.setattr(g, "_publish_state", orig_publish)
    g._stop.clear()
    g._restore_volume_on_wake = lambda **_k: None
    g._enqueue_look_ahead = lambda: None
    return g, hook, r, spawns


# ---- boot ---------------------------------------------------------------------

def test_unlocked_statue_boot_with_daemon_disabled_starts_resting(env, monkeypatch):
    g, hook, r, spawns = _boot(env, monkeypatch, "statue", "disabled")
    assert g.state.current == State.IDLE and g._statue
    assert spawns == [True]                      # subconscious starts resting
    assert g._take_boot_rest() is False          # one-shot: respawns energise
    assert g.queue.depth() == 0                  # no boot flick (motor desire)
    # _boot stops Guardian.run() after startup. Shutdown reasserts torque-off.
    assert r.calls == ["disable_motors", "disable_antennas"]
    assert r.mode == "disabled"
    assert "start" not in hook.events            # Statue: no boot chat
    assert not sleep_lock.is_locked()
    assert g._wake_word_allowed()                # listening for the wake word


def test_unlocked_statue_boot_with_daemon_enabled_is_unchanged(env, monkeypatch):
    g, _hook, _r, spawns = _boot(env, monkeypatch, "statue", "enabled")
    assert spawns == [False]                     # normal energise + wake_up
    assert g.queue.depth() > 0                   # boot flick as before


def test_unlocked_sleep_boot_rests_and_sleeps_without_lock_or_energise(
        env, monkeypatch):
    g, _hook, r, spawns = _boot(env, monkeypatch, "sleep", "disabled")
    assert spawns == [True]
    g._subconscious = _RestingSvc(r)
    g._stop_subconscious = lambda: None
    motor_state.write_motors_resting()           # what the rested start publishes
    t0 = time.monotonic()
    type(g)._boot_into_sleep(g)                  # the real worker, synchronously
    assert time.monotonic() - t0 < 5.0           # saw the rest, no energise wait
    assert g.state.current == State.SLEEPING
    assert not sleep_lock.is_locked()            # boot sleep is not a user lock
    assert "goto_sleep" not in r.calls           # never re-energised
    assert "enable_motors" not in r.calls and "wake_up" not in r.calls
    assert r.mode == "disabled"


def test_sleep_never_animates_when_daemon_reports_disabled(env, monkeypatch):
    g, _hook, r, _spawns = _boot(env, monkeypatch, "statue", "disabled")
    g._subconscious = None
    g._stop_subconscious = lambda: None
    assert g.sleep("request:request")
    assert "goto_sleep" not in r.calls
    assert motor_state.read_state()["motors_at_rest"] is True


# ---- wake word / wave stand it up --------------------------------------------

def test_wake_word_in_rested_statue_energises_and_starts_chat(env, monkeypatch):
    g, hook, r, _spawns = _boot(env, monkeypatch, "statue", "disabled")
    svc = _RestingSvc(r)
    g._subconscious = svc
    before_wake = len(r.calls)
    g._on_wake_event("hey_luna", 0.93)
    assert svc.energize >= 1
    assert r.calls[before_wake:before_wake + 2] == ["enable_motors", "wake_up"]
    assert "start" in hook.events


def test_wave_in_rested_statue_energises_before_orienting(env, monkeypatch):
    g, _hook, r, _spawns = _boot(env, monkeypatch, "statue", "disabled")
    svc = _RestingSvc(r)
    g._subconscious = svc
    before_wake = len(r.calls)
    g._enqueue_wave_back_desire()
    assert svc.energize == 1
    assert svc.motors_resting is False
    assert r.calls[before_wake:before_wake + 2] == ["enable_motors", "wake_up"]


def test_wake_word_wakes_an_unlocked_boot_sleep(env, monkeypatch):
    g, hook, r, spawns = _boot(env, monkeypatch, "sleep", "disabled")
    g._subconscious = _RestingSvc(r)
    g._stop_subconscious = lambda: None
    motor_state.write_motors_resting()
    type(g)._boot_into_sleep(g)
    assert g.state.current == State.SLEEPING and not sleep_lock.is_locked()
    g._on_wake_event("hey_luna", 0.93)
    assert g.state.current != State.SLEEPING
    assert spawns[-1] is False                   # the wake respawn energises
    assert "start" in hook.events


# ---- the persisted e-stop still wins ---------------------------------------------

def test_persisted_estop_wins_over_a_rested_statue_boot(env, monkeypatch):
    estop_latch.latch(reason="test")
    g, hook, r, _spawns = _boot(env, monkeypatch, "statue", "disabled")
    assert g._motor_estop.is_set()
    assert not g._statue                         # e-stop excludes Statue
    assert not g._wake_word_allowed()
    svc = _RestingSvc(r)
    g._subconscious = svc
    g._on_wake_event("hey_luna", 0.93)
    assert svc.energize == 0 and "enable_motors" not in r.calls
    assert "start" not in hook.events
    assert live_contracts.read_guardian_state()["motor_estop"] is True


def test_user_lock_still_survives_a_restart(env, monkeypatch):
    monkeypatch.setenv("REACHY_SLEEP_LOCK_SCOPE", "explicit")
    g1 = Guardian(state=StateMachine(initial=State.IDLE),
                  queue=DesiresQueue(path=env / "d1.jsonl"),
                  conscious=_Hook(), volume=_FakeVolume(),
                  amp=sleep_amp.SleepAmp(runner=_FakeMixer()))
    g1._spawn_subconscious = lambda: None
    g1._stop_subconscious = lambda: None
    g1._listener = _StubListener()
    assert g1.sleep(reason="request:request")
    assert sleep_lock.is_locked()
    g2, _hook, r, spawns = _boot(env, monkeypatch, "statue", "disabled")
    assert g2.state.current == State.SLEEPING
    assert spawns == []
    assert sleep_lock.is_locked()


# ---- issue #64: wake words armed by default at boot ----------------------------

def test_stale_listening_off_is_reset_and_wake_word_armed_at_boot_64(
        env, monkeypatch):
    from reachy_subconscious_expression_app.behaviours import listening
    listening.set_enabled(False)                  # stale dashboard toggle
    g, _hook, _r, _spawns = _boot(env, monkeypatch, "statue", "disabled")
    assert listening.enabled() is True
    assert g._wake_word_armed() is True
    assert live_contracts.read_guardian_state()["wake_word_armed"] is True


def test_voice_owned_listening_off_stays_off_at_boot_64(env, monkeypatch):
    from reachy_subconscious_expression_app.behaviours import listening
    listening.set_enabled(False, source="voice")
    g, _hook, _r, _spawns = _boot(env, monkeypatch, "statue", "disabled")
    assert listening.enabled() is False
    assert g._wake_word_armed() is False


def test_statue_boot_accepts_split_listener_with_stop_callback(env, monkeypatch):
    from reachy_subconscious_expression_app.guardian.voice_process import VoiceProcess

    process = VoiceProcess()
    created = []
    monkeypatch.setattr(process, "attach", created.append)
    g, _, _, _ = _boot(env, monkeypatch, "statue", "disabled", voice_process=process)

    assert len(created) == 1
    assert created[0].on_stop == g._on_stop_event
    assert created[0].on_detected == g._on_wake_event
