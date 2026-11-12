"""Statue mode (issue #48 amendment): the guardian boots into Statue — motors
up, NO chat — with the wave detector running and the wake-word armed. A wave
or a wake-word leaves Statue, greets and starts chat; when the chat ends the
guardian returns to Statue. Sleep / Guard / e-stop keep their exclusions.

Fake camera, fake pose, stub listener: no torch, no motors, no mic."""

from __future__ import annotations

import logging

import pytest

from reachy_subconscious_expression_app.core import feature_budget
from reachy_subconscious_expression_app.core.queue import DesiresQueue
from reachy_subconscious_expression_app.guard import boot, pose
from reachy_subconscious_expression_app.guardian import orchestrator as orch
from reachy_subconscious_expression_app.guardian.orchestrator import Guardian
from reachy_subconscious_expression_app.subconscious.state_machine import (
    State,
    StateMachine,
)
from tests.unit.behaviours.wave_synth import wave_sequence
from tests.unit.guardian.test_wave_wiring import _Hook, _Reachy, _ScriptedPose


class _StubListener:
    """Stateful listener double: armed flag + wanted-models flag."""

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
    # kill_motors() writes the motor-state contract — keep it off the live file.
    monkeypatch.setenv("REACHY_MOTOR_STATE_FILE", str(tmp_path / "motor_state.json"))
    from reachy_subconscious_expression_app.behaviours import listening
    monkeypatch.setattr(boot, "GUARD_ON_BOOT_FILE", tmp_path / "guard-on-boot")
    monkeypatch.setattr(listening, "LISTENING_FILE", tmp_path / "listening")
    monkeypatch.setattr(listening, "suspend_for_conversation", lambda: None)
    monkeypatch.setattr(listening, "restore_after_conversation", lambda: None)
    monkeypatch.setattr(orch, "ACTIVITY_FILE", tmp_path / "activity.ts")
    feature_budget.reset()
    yield tmp_path
    feature_budget.reset()


def _guardian(env, state=State.IDLE, seq=None):
    hook = _Hook()
    g = Guardian(state=StateMachine(initial=state),
                 queue=DesiresQueue(path=env / "desires.jsonl"),
                 conscious=hook, reachy=_Reachy())
    g._listener = _StubListener()
    g._restore_volume_on_wake = lambda **_k: None
    g._spawn_subconscious = lambda: None
    g._wave_pose = _ScriptedPose(seq if seq is not None
                                 else wave_sequence(fps=4.0, seconds=4.0))
    return g, hook


def _in_statue(env, **kw):
    g, hook = _guardian(env, **kw)
    g._wait_in_statue = True
    g._enter_statue("test")
    g.queue.drain()
    return g, hook


def _wave(g):
    return [g._wave_tick(now=100.0 + t) for t, _k in
            wave_sequence(fps=4.0, seconds=4.0)]


def _run_boot(env, monkeypatch, mode):
    """Drive the real run() through boot (stub listener, no worker loops)."""
    if mode is not None:
        boot.set_mode(mode)
    monkeypatch.setattr(orch, "WakeWordListener", _StubListener)
    hook = _Hook()
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=DesiresQueue(path=env / "desires.jsonl"),
                 conscious=hook)
    for name in ("_spawn_subconscious", "_prebuild_wake_cache_worker",
                 "_inactivity_loop", "_request_poll_loop", "_wave_loop",
                 "_active_mode_loop", "_subconscious_supervisor_loop",
                 "_agent_run_watcher_loop", "_boot_into_sleep",
                 "_boot_into_guard"):
        monkeypatch.setattr(g, name, lambda: None)
    orig_publish = g._publish_state

    def _spy(*a, **k):
        orig_publish(*a, **k)
        g._stop.set()

    monkeypatch.setattr(g, "_publish_state", _spy)
    assert g.run() == 0
    return g, hook


# ---- boot ------------------------------------------------------------------

def test_boot_statue_starts_no_chat_and_lands_in_statue(env, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    g, hook = _run_boot(env, monkeypatch, "statue")
    assert "start" not in hook.events                 # no auto chat on boot
    assert g._statue and g._wait_in_statue
    assert g.state.current == State.IDLE
    assert g._listener.is_armed()                     # wake-word live in Statue
    assert g._listener.models_wanted
    assert feature_budget.holder() == feature_budget.WAKEWORD
    assert pose._budget_allows()                      # wave pose may still load
    assert "boot mode = statue" in caplog.text


def test_boot_default_is_statue_when_unset(env, monkeypatch):
    g, hook = _run_boot(env, monkeypatch, None)       # no boot file at all
    assert boot.mode() == "statue"
    assert "start" not in hook.events and g._statue


def test_boot_awake_keeps_auto_chat(env, monkeypatch):
    g, hook = _run_boot(env, monkeypatch, "awake")
    # Boot starts the conversation; the guardian then hangs it up cleanly on
    # stop (shutdown hook — never leave a live conv thread behind).
    assert hook.events == ["start", "stop"]
    assert not g._statue and not g._wait_in_statue


def test_statue_skips_idle_step(env, monkeypatch):
    """Statue is on the return-to-sleep timer (no indefinite wait)."""
    g, _hook = _in_statue(env)
    slept = []
    monkeypatch.setattr(
        g, "sleep", lambda reason="manual", lock=None: slept.append(reason))
    monkeypatch.setattr(g, "last_user_event_age", lambda: 1e9)
    g.t_idle_sleep_s = 0.05
    ticks = {"n": 0}

    def _wait(_t):
        ticks["n"] += 1
        return ticks["n"] > 3

    monkeypatch.setattr(g._stop, "wait", _wait)
    monkeypatch.setattr(g._stop, "is_set", lambda: ticks["n"] > 3)
    g._inactivity_loop()
    assert slept, "Statue must not skip the return-to-sleep timer"


# ---- wave / wake-word from Statue -----------------------------------------

def test_wave_in_statue_greets_and_starts_chat(env):
    g, hook = _in_statue(env)
    assert g._wave_eligible()                         # vision runs in Statue
    out = _wave(g)
    assert out.count("triggered") == 1
    assert hook.events == ["start"]
    greets = [d for d in g.queue.drain() if d.intent == "greet"]
    assert len(greets) == 1 and greets[0].announce_text
    assert not g._statue and g._wait_in_statue        # left Statue, will return
    assert not g._listener.is_armed()                 # chat owns the mic
    assert feature_budget.holder() == feature_budget.VISION


def test_pose_model_loads_alongside_wakeword_in_statue(env):
    g, _hook = _in_statue(env)
    assert feature_budget.holder() == feature_budget.WAKEWORD
    est = pose.PoseEstimator(loader=lambda w, s: (lambda f: None),
                             weights_resolver=lambda: "/w.pt")
    est.primary_keypoints(object())
    assert est.loaded


def test_wake_word_from_statue_starts_chat(env):
    g, hook = _in_statue(env)
    assert g._wake_word_allowed() and g._listener.is_armed()
    g._on_wake_event("okay_nabu", 0.95)
    assert "start" in hook.events
    assert any(d.intent == "greet" for d in g.queue.drain())
    assert not g._statue and g._wait_in_statue


def test_folded_supervisor_tick_keeps_statue_armed(env):
    """The folded app's awake-disarm tick must not fight the Statue arm
    (live bug: it disarmed every 5 s and the poll loop re-armed)."""
    g, hook = _in_statue(env)
    g._manage_wake_for_conv = True
    g._reconcile_wake_arm_for_conversation()
    assert g._listener.is_armed()
    g._start_conversation(reason="test")              # chat -> lockout again
    g._listener.resume()
    g._reconcile_wake_arm_for_conversation()
    assert not g._listener.is_armed()


def test_webui_statue_verb_enters_statue(env):
    g, hook = _guardian(env)
    hook._active = True                               # chat running beforehand
    g._handle_request_verb("wake", arg="statue")
    assert "stop" in hook.events and "start" not in hook.events
    assert g._statue and g._wait_in_statue and g._listener.is_armed()


def test_body_only_wake_clears_statue_home(env):
    g, _hook = _in_statue(env)
    g._handle_request_verb("wake", arg="puppet")
    assert not g._statue and not g._wait_in_statue
    assert not g._reconcile_statue(now=1e9)


# ---- chat end -> back to Statue -------------------------------------------

def test_hang_up_returns_to_statue(env):
    g, hook = _in_statue(env)
    _wave(g)
    assert hook.events == ["start"]
    g.terminate_conv(reason="test")
    assert hook.events == ["start", "stop"]
    assert g._statue and g.state.current == State.IDLE
    assert g._listener.is_armed() and g._listener.models_wanted
    assert feature_budget.holder() == feature_budget.WAKEWORD
    assert g._wave_eligible()                         # waiting for the next wave


def test_chat_ending_on_its_own_returns_after_grace(env):
    g, hook = _in_statue(env)
    g._start_conversation(reason="test")
    assert not g._statue
    left = g._statue_left_ts
    assert not g._reconcile_statue(now=left + 1.0)    # chat still running
    hook._active = False                              # conv thread ended
    assert not g._reconcile_statue(now=left + 1.0)    # within grace
    assert g._reconcile_statue(now=left + g.STATUE_RETURN_GRACE_S + 0.1)
    assert g._statue and g._wake_word_allowed()


def test_no_statue_return_without_statue_home(env):
    """Boot mode 'awake' (no Statue home): a chat ending stays plain IDLE."""
    g, hook = _guardian(env)
    g._start_conversation(reason="test")
    hook._active = False
    g.terminate_conv(reason="test")
    assert not g._statue and not g._reconcile_statue(now=1e9)
    assert not g._wake_word_allowed()


# ---- exclusions -------------------------------------------------------------

def test_sleep_excludes_statue(env):
    g, _hook = _in_statue(env)
    g.sleep(reason="test")
    assert not g._statue and g.state.current == State.SLEEPING
    assert not g._reconcile_statue(now=1e9)
    assert not g._wave_eligible()
    assert not pose._budget_allows()                  # pose off while sleeping


def test_guard_excludes_statue(env):
    g, _hook = _in_statue(env)
    g._drop_statue("guard")                           # as _enter_guard_mode does
    g._guard_mode_active = True
    assert not g._statue and not g._wake_word_allowed()
    assert not g._reconcile_statue(now=1e9)
    assert not g._wave_eligible()
    g._guard_mode_active = False                      # guard exits -> back home
    assert g._reconcile_statue(now=1e9) and g._statue


def test_enter_guard_mode_drops_statue(env, monkeypatch):
    g, _hook = _in_statue(env)
    monkeypatch.setattr(g, "_drop_statue",
                        lambda reason: (_ for _ in ()).throw(RuntimeError(reason)))
    with pytest.raises(RuntimeError, match="guard"):
        g._enter_guard_mode("test")


def test_estop_excludes_statue(env):
    g, _hook = _in_statue(env)
    g.kill_motors(reason="test")
    assert not g._statue and not g._wake_word_allowed()
    assert not g._reconcile_statue(now=1e9)
    assert not g._wave_eligible()


def test_wave_heartbeat_logs_counts(env, caplog):
    g, _hook = _in_statue(env)
    g._wave_stats_reset()
    with caplog.at_level(logging.INFO):
        for t, _k in wave_sequence(fps=4.0, seconds=1.0):
            g._wave_heartbeat(now=g._wave_stats_ts + 1.0)
            g._wave_tick(now=100.0 + t)
        assert g._wave_heartbeat(now=g._wave_stats_ts + g.WAVE_HEARTBEAT_S + 1)
    msg = [r.getMessage() for r in caplog.records if "heartbeat" in r.getMessage()]
    assert msg and "person=4" in msg[-1] and "hand-raised=4" in msg[-1]
    assert "statue=True" in msg[-1]
    assert any("hand raised" in r.getMessage() for r in caplog.records)


def test_boot_restores_stale_listening_hold(monkeypatch, tmp_path):
    # Not the ``env`` fixture: it stubs suspend/restore; use the real ones.
    from reachy_subconscious_expression_app.behaviours import listening
    monkeypatch.setattr(listening, "LISTENING_FILE", tmp_path / "listening")
    monkeypatch.setattr(listening, "PREV_FILE", tmp_path / "listening-before-chat")
    listening.set_enabled(True)
    listening.suspend_for_conversation()          # a chat started...
    assert not listening.enabled()                # ...and the guardian restarted
    assert Guardian._restore_stale_listening_hold()
    assert listening.enabled() and not listening.held_by_conversation()
    assert not Guardian._restore_stale_listening_hold()   # idempotent
