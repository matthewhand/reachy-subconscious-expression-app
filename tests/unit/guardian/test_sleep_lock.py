"""Sleep lock (docs/SLEEP_LOCK.md): once asleep, stay asleep until a deliberate
wake. Wake-words and waves are logged but ignored while locked; the ``wake``
verb (WebUI Wake / POST /wake), a forced simulated wake or ``sleep_unlock``
clear it; the lock persists across a guardian restart; the env knob disables
it. Plus the speaker-amp (``PCM,1``) drop on Sleep / restore on wake.

Stub listener, fake mixer runner, no motors, no mic, no amixer."""

from __future__ import annotations

import json
import logging

import pytest

from reachy_subconscious_expression_app.audio import night_volume, sleep_amp, volume
from reachy_subconscious_expression_app.behaviours import boot_chime, sleep_lock
from reachy_subconscious_expression_app.core import feature_budget, live_contracts
from reachy_subconscious_expression_app.core.queue import DesiresQueue
from reachy_subconscious_expression_app.guard import boot
from reachy_subconscious_expression_app.guardian import orchestrator as orch
from reachy_subconscious_expression_app.guardian.orchestrator import Guardian
from reachy_subconscious_expression_app.subconscious.state_machine import (
    State,
    StateMachine,
)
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
    def on_sleep(self, *_a): pass
    def on_wake(self): pass
    def is_wake_locked(self): return False


class _FakeVolume:
    """PCM (index 0) double — records calls, never shells out."""

    def __init__(self):
        self.calls: list[tuple] = []

    def fade_to_silence(self, cancel_fn=None, **_k):
        self.calls.append(("fade",))

    def restore_full(self):
        self.calls.append(("restore_full",))
        return True

    def set_percent(self, p):
        self.calls.append(("set", p))
        return True

    def current_percent(self):
        return 50


class _Result:
    def __init__(self, stdout=""):
        self.stdout = stdout
        self.returncode = 0


class _FakeMixer:
    """amixer runner double for the amp control: tracks the PCM,1 level."""

    def __init__(self, level=100):
        self.level = level
        self.muted = False
        self.argv: list[list[str]] = []

    def __call__(self, argv):
        argv = list(argv)
        self.argv.append(argv)
        if argv[1] == "sget":
            return _Result(f"Mono: Playback 60 [{self.level}%] [0.00dB] "
                           f"[{'off' if self.muted else 'on'}]")
        if argv[1] == "sset":
            self.level = int(argv[3].rstrip("%"))
            if "mute" in argv[4:]:
                self.muted = True
            if "unmute" in argv[4:]:
                self.muted = False
        return _Result()

    def sets(self):
        return [a for a in self.argv if a[1] == "sset"]


@pytest.fixture
def env(tmp_path, monkeypatch):
    # The boot and wake paths can synthesize chimes and rebuild wake greetings.
    # Exercise their state transitions with an inert cache and a fake mixer.
    monkeypatch.setattr(boot_chime, "enabled", lambda: False)
    monkeypatch.setattr(Guardian, "_prebuild_wake_cache_worker", lambda self: None)
    monkeypatch.setattr(Guardian, "maybe_resynth_wake_cache", lambda self: False)
    monkeypatch.setattr(volume, "_subprocess_runner", _FakeMixer())
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("REACHY_GUARDIAN_STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setenv("REACHY_GUARDIAN_REQUEST_FILE", str(tmp_path / "request.txt"))
    monkeypatch.setenv("REACHY_WAKE_EVENT_HISTORY_FILE", str(tmp_path / "wake-ev.jsonl"))
    monkeypatch.setenv("REACHY_GUARDIAN_STATE_HISTORY_FILE", str(tmp_path / "gs-hist.jsonl"))
    monkeypatch.setenv("REACHY_MOTOR_STATE_FILE", str(tmp_path / "motor_state.json"))
    monkeypatch.setenv("REACHY_CONV_PIDFILE", str(tmp_path / "conv.pid"))
    monkeypatch.setenv("REACHY_SLEEP_LOCK_FILE", str(tmp_path / "sleep-lock"))
    # Production default: the lock is ON (conftest turns it off suite-wide).
    monkeypatch.delenv("REACHY_SLEEP_LOCK", raising=False)
    monkeypatch.delenv("REACHY_SLEEP_LOCK_SCOPE", raising=False)
    monkeypatch.delenv("REACHY_SLEEP_LOCK_PAUSE_LISTENER", raising=False)
    from reachy_subconscious_expression_app.behaviours import listening
    monkeypatch.setattr(boot, "GUARD_ON_BOOT_FILE", tmp_path / "guard-on-boot")
    monkeypatch.setattr(listening, "LISTENING_FILE", tmp_path / "listening")
    monkeypatch.setattr(listening, "suspend_for_conversation", lambda: None)
    monkeypatch.setattr(listening, "restore_after_conversation", lambda: None)
    monkeypatch.setattr(orch, "ACTIVITY_FILE", tmp_path / "activity.ts")
    # Scheduled scope (the default): the quiet window drives the lock. Point
    # the night-volume state file at tmp and engage a FULL-DAY window so the
    # default-assumption "a sleep locks" tests keep their meaning; per-test
    # rewrites cover the out-of-window / auto-release paths.
    monkeypatch.setattr(night_volume, "STATE_FILE",
                        tmp_path / "night-volume.json")
    (tmp_path / "night-volume.json").write_text(json.dumps(
        {"enabled": True, "start": "00:00", "end": "23:59"}))
    feature_budget.reset()
    yield tmp_path
    feature_budget.reset()


def _guardian(env, state=State.IDLE, amp=None):
    hook = _Hook()
    g = Guardian(state=StateMachine(initial=state),
                 queue=DesiresQueue(path=env / "desires.jsonl"),
                 conscious=hook, reachy=_Reachy(), volume=_FakeVolume(),
                 amp=amp if amp is not None else sleep_amp.SleepAmp(
                     runner=_FakeMixer()))
    g._listener = _StubListener()
    spawned: list[int] = []
    g._spawn_subconscious = lambda: spawned.append(1)
    g._stop_subconscious = lambda: None
    g._enqueue_look_ahead = lambda: None
    g._spawned = spawned
    return g, hook


def _join_fade(g):
    t = g._volume_fade_thread
    if t is not None:
        t.join(timeout=5)


def _asleep(env, **kw):
    g, hook = _guardian(env, **kw)
    assert g.sleep(reason="request:request")
    _join_fade(g)                                # fade thread then mutes amp
    g.queue.drain()
    g._spawned.clear()
    return g, hook


def _published():
    return live_contracts.read_guardian_state()


# ---- lock set on sleep ------------------------------------------------------

def test_sleep_sets_persistent_lock_and_publishes_it(env):
    g, _ = _asleep(env)
    assert g.state.current == State.SLEEPING
    assert sleep_lock.is_locked()
    rec = json.loads((env / "sleep-lock").read_text())
    assert rec["locked"] is True and rec["reason"] == "request:request"
    assert _published()["sleep_locked"] is True
    assert g._sleep_locked()


def test_idle_auto_sleep_does_not_lock_outside_the_window(env):
    """The lock is scheduler-driven: idle auto-sleep OUTSIDE the quiet window
    never locks (issue #59's intent — a daytime idle must not deafen)."""
    (env / "night-volume.json").write_text(json.dumps({"enabled": False}))
    g, _ = _guardian(env)
    g.sleep(reason="idle-mode")
    assert g.state.current == State.SLEEPING
    assert not sleep_lock.is_locked()
    g2, _ = _guardian(env)
    g2.sleep(reason="inactivity-timer")
    assert not sleep_lock.is_locked()


def test_boot_into_sleep_does_not_lock_by_default(env):
    """Scheduled scope (the default): an out-of-window boot sleep never locks."""
    assert sleep_lock.scope() == sleep_lock.SCOPE_SCHEDULED
    (env / "night-volume.json").write_text(json.dumps({"enabled": False}))
    g, _ = _guardian(env)
    g.sleep("boot")
    assert g.state.current == State.SLEEPING
    assert not sleep_lock.is_locked()


def test_default_scope_is_scheduled(env):
    assert sleep_lock.scope() == sleep_lock.SCOPE_SCHEDULED


def test_scheduled_scope_locks_only_inside_the_window(env):
    """Inside the quiet window ANY sleep reason locks (it is bedtime);
    outside it none does — the default unlocked-by-day behaviour."""
    # Full-day window (the fixture): a sleep locks regardless of reason.
    assert sleep_lock.scheduler_locks()
    for reason in ("request:request", "request:conv_sleep_tool", "manual",
                   "webui", "operator", "idle-mode", "boot"):
        assert sleep_lock.should_lock_for(reason), reason
    # Empty schedule (never-active window): nothing locks.
    (env / "night-volume.json").write_text(
        json.dumps({"enabled": True, "start": "00:00", "end": "00:00"}))
    assert not sleep_lock.scheduler_locks()
    for reason in ("request:request", "manual", "idle-mode", "boot"):
        assert not sleep_lock.should_lock_for(reason), reason


def test_scheduled_lock_auto_releases_when_the_window_ends(env):
    """A night sleep must not stay deaf into the morning: the supervisor
    reconcile releases the lock once the quiet window ends."""
    g, hook = _asleep(env)
    assert sleep_lock.is_locked()
    assert g.state.current == State.SLEEPING
    # The window ends (schedule disabled)...
    (env / "night-volume.json").write_text(json.dumps({"enabled": False}))
    g._reconcile_scheduled_sleep_lock()
    # ...and the lock is gone, with the wake word re-armed while still asleep.
    assert not sleep_lock.is_locked()
    assert g._listener.is_armed()
    assert _published()["sleep_locked"] is False


def test_scheduled_reconcile_keeps_an_explicit_scope_lock(env, monkeypatch):
    """``explicit``/``all`` locks are deliberate — the schedule must not
    release them; only a deliberate wake / sleep_unlock clears those."""
    monkeypatch.setenv("REACHY_SLEEP_LOCK_SCOPE", "all")
    g, _ = _asleep(env)
    assert sleep_lock.is_locked()
    (env / "night-volume.json").write_text(json.dumps({"enabled": False}))
    g._reconcile_scheduled_sleep_lock()
    assert sleep_lock.is_locked()


def test_scope_all_restores_lock_on_every_sleep(env, monkeypatch):
    monkeypatch.setenv("REACHY_SLEEP_LOCK_SCOPE", "all")
    g, _ = _guardian(env)
    g.sleep(reason="idle-mode")
    assert sleep_lock.is_locked()


def test_scope_explicit_only_locks_operator_sleeps(env, monkeypatch):
    monkeypatch.setenv("REACHY_SLEEP_LOCK_SCOPE", "explicit")
    g, _ = _guardian(env)
    g.sleep(reason="inactivity-timer")
    assert not sleep_lock.is_locked()
    # An explicit sleep while already asleep still locks.
    g.sleep(reason="request:request")
    assert sleep_lock.is_locked()


# ---- triggers ignored while locked -------------------------------------------

def test_wake_word_is_logged_but_ignored_while_locked(env, caplog):
    caplog.set_level(logging.INFO)
    g, hook = _asleep(env)
    g._on_wake_event("hey_luna", 0.91)
    assert g.state.current == State.SLEEPING
    assert g._spawned == []                     # no subconscious → no energise
    assert "start" not in hook.events           # no chat
    assert g.queue.depth() == 0                 # no ack flick / greet
    assert sleep_lock.is_locked()
    # Logged + ledgered for diagnosis.
    evs = live_contracts.read_wake_events()
    assert evs and evs[-1]["model"] == "hey_luna"
    assert "sleep lock: ignoring wake-word hey_luna" in caplog.text


def test_all_wake_word_routes_ignored_while_locked(env):
    g, hook = _asleep(env)
    for model in ("okay_nabu", "hey_luna", "help", "guard"):
        g._on_wake_event(model, 1.0)
    assert g.state.current == State.SLEEPING
    assert not g._guard_mode_active
    assert g._spawned == []
    assert "start" not in hook.events


def test_wave_is_ignored_while_locked(env):
    g, hook = _asleep(env)
    assert g._wave_eligible() is False
    g._wave_start_chat()
    assert "start" not in hook.events
    assert g.state.current == State.SLEEPING


def test_non_deliberate_wake_is_refused_while_locked(env):
    g, _ = _asleep(env)
    assert g.wake(reason="wakeword:okay_nabu") is False
    assert g.wake(reason="reset_head", start_conversation=False) is False
    assert g.state.current == State.SLEEPING
    assert g._spawned == []


def test_urgent_notify_does_not_wake_or_raise_volume_while_locked(env, monkeypatch):
    import reachy_subconscious_expression_app.notifications as notif
    monkeypatch.setattr(notif, "peek_has_urgent", lambda: True)
    g, _ = _asleep(env)
    g._volume.calls.clear()
    g._reconcile_urgent_notify_wake()
    assert g.state.current == State.SLEEPING
    assert ("restore_full",) not in g._volume.calls


def test_reset_head_verb_does_not_wake_while_locked(env):
    g, _ = _asleep(env)
    g._handle_reset_head_verb()
    assert g.state.current == State.SLEEPING
    assert g._spawned == []


def test_plain_simulate_wake_respects_the_lock(env):
    g, _hook = _asleep(env)
    g._handle_request_verb(live_contracts.VERB_SIMULATE_WAKE, arg="okay_nabu")
    assert g.state.current == State.SLEEPING
    assert sleep_lock.is_locked()


# ---- deliberate wake unlocks ----------------------------------------------------

def test_wake_verb_is_deliberate_and_clears_the_lock(env):
    g, _hook = _asleep(env)
    g._handle_request_verb(live_contracts.VERB_WAKE)
    assert g.state.current != State.SLEEPING
    assert g._spawned == [1]
    assert not sleep_lock.is_locked()
    assert _published()["sleep_locked"] is False


def test_body_only_wake_verb_also_unlocks(env):
    g, _hook = _asleep(env)
    g._handle_request_verb(live_contracts.VERB_WAKE, arg="no_conv")
    assert g.state.current == State.IDLE
    assert not sleep_lock.is_locked()


def test_forced_simulate_wake_unlocks_and_wakes(env):
    g, _hook = _asleep(env)
    g._handle_request_verb(live_contracts.VERB_SIMULATE_WAKE, arg="okay_nabu,force")
    assert not sleep_lock.is_locked()
    assert g.state.current != State.SLEEPING


def test_sleep_unlock_verb_clears_lock_but_stays_asleep(env):
    g, _hook = _asleep(env)
    g._handle_request_verb(live_contracts.VERB_SLEEP_UNLOCK)
    assert g.state.current == State.SLEEPING
    assert not sleep_lock.is_locked()
    assert _published()["sleep_locked"] is False
    # …and now a wake-word works again.
    g._on_wake_event("okay_nabu", 0.95)
    assert g.state.current != State.SLEEPING


def test_next_sleep_relocks_after_a_deliberate_wake(env):
    g, _ = _asleep(env)
    g._handle_request_verb(live_contracts.VERB_WAKE, arg="no_conv")
    assert not sleep_lock.is_locked()
    g.sleep(reason="request:request")
    assert sleep_lock.is_locked()


# ---- persistence across a restart ----------------------------------------------

def _run_boot(env, monkeypatch, amp=None, reachy=None):
    monkeypatch.setattr(orch, "WakeWordListener", _StubListener)
    hook = _Hook()
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=DesiresQueue(path=env / "desires.jsonl"),
                 conscious=hook, volume=_FakeVolume(), reachy=reachy,
                 amp=amp if amp is not None else sleep_amp.SleepAmp(
                     runner=_FakeMixer()))
    if isinstance(reachy, _DaemonReachy):
        monkeypatch.setattr(g, "_daemon_motor_mode", lambda: reachy.mode)
    spawned: list[int] = []
    monkeypatch.setattr(g, "_spawn_subconscious", lambda: spawned.append(1))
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
    return g, hook, spawned


def test_lock_persists_across_a_guardian_restart(env, monkeypatch):
    g1, _ = _asleep(env)
    del g1                                        # "restart"
    boot.set_mode("statue")                       # lock beats the boot mode
    g2, hook, spawned = _run_boot(env, monkeypatch)
    assert g2.state.current == State.SLEEPING
    assert spawned == []                          # subconscious never spawned
    assert "start" not in hook.events             # no boot chat
    assert not g2._statue
    assert _published()["sleep_locked"] is True
    # Still locked in the new process: a wake-word is ignored…
    g2._on_wake_event("hey_luna", 0.9)
    assert g2.state.current == State.SLEEPING
    # …until the deliberate wake.
    g2._enqueue_look_ahead = lambda: None
    g2._handle_request_verb(live_contracts.VERB_WAKE, arg="no_conv")
    assert g2.state.current == State.IDLE
    assert not sleep_lock.is_locked()


# ---- reboot whine: the daemon energises on start; a locked boot torques off ----

class _DaemonReachy(_Reachy):
    """Shared-handle double wired to a fake daemon motor mode. Records every
    call so a test can assert goto_sleep ran (or did not) before disable."""

    def __init__(self, mode="enabled", sticky=False):
        self.mode = mode
        self.calls: list[str] = []
        self._sticky = sticky              # disable_motors leaves it enabled

    def goto_sleep(self):
        self.calls.append("goto_sleep")

    def disable_motors(self, ids=None):
        self.calls.append("disable_motors" if ids is None
                          else "disable_antennas")
        if not self._sticky:
            self.mode = "disabled"

    def enable_motors(self, ids=None):     # must never be called
        self.calls.append("enable_motors")
        self.mode = "enabled"

    def goto_target(self, *a, **k):
        self.calls.append("goto_target")
        self.last_goto = (a, k)

    def wake_up(self):                     # must never be called
        self.calls.append("wake_up")


def _motor_rest():
    from reachy_subconscious_expression_app.subconscious import motor_state
    st = motor_state.read_state()
    return None if st is None else st.get("motors_at_rest")


def test_locked_boot_torques_off_daemon_enabled_motors(env, monkeypatch):
    """Reboot: daemon wake_up_on_start energised the motors. The locked boot
    must lower the head (goto_sleep) then disable — not leave them whining."""
    _asleep(env)
    (env / "motor_state.json").unlink(missing_ok=True)
    r = _DaemonReachy(mode="enabled")
    g, hook, spawned = _run_boot(env, monkeypatch, reachy=r)
    assert g.state.current == State.SLEEPING
    assert spawned == []
    assert r.calls[:2] == ["goto_sleep", "disable_motors"]
    assert "enable_motors" not in r.calls and "wake_up" not in r.calls
    assert r.mode == "disabled"
    assert _motor_rest() is True
    assert _published()["sleep_locked"] is True
    assert "start" not in hook.events


def test_locked_boot_animate_knob_off_disables_without_goto_sleep(env, monkeypatch):
    monkeypatch.setenv("REACHY_SLEEP_LOCK_BOOT_ANIMATE", "0")
    _asleep(env)
    r = _DaemonReachy(mode="enabled")
    g, _hook, _spawned = _run_boot(env, monkeypatch, reachy=r)
    assert g.state.current == State.SLEEPING
    assert "goto_sleep" not in r.calls
    assert r.calls[0] == "disable_motors"
    assert r.mode == "disabled"
    assert _motor_rest() is True


def test_locked_boot_with_daemon_already_disabled_never_moves(env, monkeypatch):
    """--no-wake-up-on-start: the daemon boots disabled. No goto_sleep (it
    would re-energise a resting robot), no enable — just publish rest."""
    _asleep(env)
    (env / "motor_state.json").unlink(missing_ok=True)
    r = _DaemonReachy(mode="disabled")
    g, _hook, spawned = _run_boot(env, monkeypatch, reachy=r)
    assert g.state.current == State.SLEEPING
    assert spawned == []
    assert "goto_sleep" not in r.calls
    assert "enable_motors" not in r.calls and "wake_up" not in r.calls
    assert r.mode == "disabled"
    assert _motor_rest() is True


def test_locked_boot_retries_then_asks_daemon_when_disable_does_not_stick(
        env, monkeypatch):
    from reachy_subconscious_expression_app.core import daemon_motors
    _asleep(env)
    r = _DaemonReachy(mode="enabled", sticky=True)
    posted: list[int] = []

    def _post(**_k):
        posted.append(1)
        r.mode = "disabled"
        return True

    monkeypatch.setattr(daemon_motors, "set_mode_disabled", _post)
    g, _hook, _spawned = _run_boot(env, monkeypatch, reachy=r)
    assert g.state.current == State.SLEEPING
    assert r.calls.count("disable_motors") == 2      # first try + one retry
    assert posted == [1]
    assert r.mode == "disabled"
    assert _motor_rest() is True


def test_persisted_estop_is_restored_on_restart(env, monkeypatch):
    from reachy_subconscious_expression_app.behaviours import estop_latch
    g1, _ = _guardian(env)
    g1.kill_motors(reason="test")
    assert estop_latch.is_latched()
    assert (env / "motor-estop").exists() or estop_latch.latch_file().exists()
    del g1                                            # "reboot"
    boot.set_mode("statue")                           # not sleep-locked
    r = _DaemonReachy(mode="enabled")
    g2, hook, _spawned = _run_boot(env, monkeypatch, reachy=r)
    assert g2._motor_estop.is_set()
    assert _published()["motor_estop"] is True
    assert "goto_sleep" not in r.calls                # e-stop: no animation
    assert "disable_motors" in r.calls and r.mode == "disabled"
    assert not g2._statue                             # e-stop excludes Statue
    assert not g2._wake_word_allowed()
    # A deliberate wake does NOT clear it; only enable_motors does.
    g2._handle_request_verb(live_contracts.VERB_WAKE, arg="no_conv")
    assert g2._motor_estop.is_set() and estop_latch.is_latched()
    g2.enable_motors(reason="test")
    assert not g2._motor_estop.is_set()
    assert not estop_latch.is_latched()


def test_locked_boot_restores_both_lock_and_estop(env, monkeypatch):
    from reachy_subconscious_expression_app.behaviours import estop_latch
    g1, _ = _asleep(env)
    g1.kill_motors(reason="test")
    del g1
    r = _DaemonReachy(mode="enabled")
    g2, _hook, spawned = _run_boot(env, monkeypatch, reachy=r)
    assert g2.state.current == State.SLEEPING
    assert spawned == []
    assert g2._motor_estop.is_set() and estop_latch.is_latched()
    assert "goto_sleep" not in r.calls                # e-stop: no animation
    assert r.mode == "disabled"
    pub = _published()
    assert pub["sleep_locked"] is True and pub["motor_estop"] is True


def test_estop_persist_knob_off_ignores_the_file(env, monkeypatch):
    from reachy_subconscious_expression_app.behaviours import estop_latch
    estop_latch.latch(reason="stale")
    monkeypatch.setenv("REACHY_ESTOP_PERSIST", "off")
    boot.set_mode("statue")
    g, _hook, _spawned = _run_boot(env, monkeypatch)
    assert not g._motor_estop.is_set()


def test_unlocked_restart_boots_normally(env, monkeypatch):
    # Deliberate wake/unlock inside the window must survive a restart —
    # do not invent a scheduled lock from the clock alone.
    night_volume.note_held_wake()
    boot.set_mode("statue")
    g, _hook, spawned = _run_boot(env, monkeypatch)
    assert g.state.current == State.IDLE
    assert spawned == [1]


def test_lock_file_survives_a_fresh_module_read(env):
    _asleep(env)
    rec = sleep_lock.read()
    assert rec and rec["locked"] is True and "since" in rec


# ---- the knob ----------------------------------------------------------------

def test_knob_off_disables_the_lock(env, monkeypatch):
    monkeypatch.setenv("REACHY_SLEEP_LOCK", "off")
    g, _hook = _asleep(env)
    assert not (env / "sleep-lock").exists()
    assert _published()["sleep_locked"] is False
    g._on_wake_event("okay_nabu", 0.95)           # historical behaviour
    assert g.state.current != State.SLEEPING


def test_knob_off_ignores_a_stale_lock_file_on_boot(env, monkeypatch):
    (env / "sleep-lock").write_text('{"locked": true}')
    monkeypatch.setenv("REACHY_SLEEP_LOCK", "0")
    boot.set_mode("statue")
    g, _, spawned = _run_boot(env, monkeypatch)
    assert g.state.current == State.IDLE
    assert spawned == [1]


def test_pause_listener_knob_pauses_detectors_while_locked(env, monkeypatch):
    monkeypatch.setenv("REACHY_SLEEP_LOCK_PAUSE_LISTENER", "on")
    g, _ = _asleep(env)
    assert g._listener.is_armed() is False
    g._handle_request_verb(live_contracts.VERB_SLEEP_UNLOCK)
    assert g._listener.is_armed() is True


def test_default_keeps_detectors_armed_while_locked(env):
    g, _ = _asleep(env)
    assert g._listener.is_armed() is True        # so ignored wakes are logged


# ---- speaker amp (PCM,1) ---------------------------------------------------------

@pytest.fixture
def amp_on(monkeypatch):
    monkeypatch.setenv("REACHY_AMP_CONTROL", "PCM,1")
    monkeypatch.delenv("REACHY_SLEEP_AMP_PCT", raising=False)
    monkeypatch.delenv("REACHY_WAKE_AMP_PCT", raising=False)


def test_sleep_mutes_amp_and_deliberate_wake_restores_it(env, amp_on):
    mixer = _FakeMixer(level=100)
    g, _ = _asleep(env, amp=sleep_amp.SleepAmp(runner=mixer))
    assert mixer.sets()[-1] == ["amixer", "sset", "PCM,1", "0%", "mute"]
    assert mixer.level == 0 and mixer.muted
    assert sleep_amp.SleepAmp.saved_level() == 100
    # Locked: wake-word, chat re-entry and a direct restore can't raise it.
    g._on_wake_event("hey_luna", 0.9)
    g._chat_volume_up("test")
    g._amp_restore("test")
    assert mixer.level == 0 and mixer.muted
    # Deliberate wake restores the pre-sleep level + unmutes.
    g._handle_request_verb(live_contracts.VERB_WAKE, arg="no_conv")
    assert mixer.sets()[-1] == ["amixer", "sset", "PCM,1", "100%", "unmute"]
    assert mixer.level == 100 and not mixer.muted
    assert sleep_amp.SleepAmp.saved_level() is None


def test_sleep_amp_level_knob_and_chat_entry_restore(env, amp_on, monkeypatch):
    monkeypatch.setenv("REACHY_SLEEP_AMP_PCT", "10")
    mixer = _FakeMixer(level=40)
    g, _ = _asleep(env, amp=sleep_amp.SleepAmp(runner=mixer))
    assert mixer.sets()[-1] == ["amixer", "sset", "PCM,1", "10%"]
    g._handle_request_verb(live_contracts.VERB_SLEEP_UNLOCK)
    # Chat entry (awake) restores the remembered level.
    g.state.transition(State.IDLE, reason="test")
    g._chat_volume_up("test")
    assert mixer.level == 40 and not mixer.muted


def test_amp_restore_leaves_an_operator_awake_level_alone(env, amp_on):
    mixer = _FakeMixer(level=35)                  # nothing saved, above sleep
    assert sleep_amp.SleepAmp(runner=mixer).restore() is False
    assert mixer.sets() == []


def test_locked_boot_drops_the_amp_without_spawning(env, amp_on, monkeypatch):
    _asleep(env)
    mixer = _FakeMixer(level=100)
    g, _, spawned = _run_boot(env, monkeypatch,
                              amp=sleep_amp.SleepAmp(runner=mixer))
    _join_fade(g)
    assert spawned == []
    assert ["amixer", "sset", "PCM,1", "0%", "mute"] in mixer.sets()


def test_amp_disabled_by_knob_never_shells_out(env, monkeypatch):
    monkeypatch.setenv("REACHY_AMP_CONTROL", "none")
    mixer = _FakeMixer()
    amp = sleep_amp.SleepAmp(runner=mixer)
    assert amp.down_for_sleep() is False and amp.restore() is False
    assert mixer.argv == []


class _RecCtl:
    """night-volume controller double (stands in for the #53 dual-PCM
    VolumeController, which moves PCM and PCM,1 together)."""

    def __init__(self, cur=20):
        self.cur = cur
        self.sets: list[int] = []

    def current_percent(self):
        return self.cur

    def set_percent(self, p):
        self.sets.append(p)
        self.cur = p
        return True


def _night_cfg(monkeypatch, tmp_path, applied):
    monkeypatch.setattr(night_volume, "STATE_FILE", tmp_path / "nv.json")
    (tmp_path / "nv.json").write_text(json.dumps({
        "enabled": True, "start": "22:00", "end": "07:00", "volume_pct": 20,
        "applied_phase": applied, "pre_night_volume": 100}))
    # Isolate from any SFX mute latch left by other tests / the host.
    monkeypatch.setattr(night_volume.NightVolumeScheduler, "_sfx_master_muted",
                        staticmethod(lambda: False))
    monkeypatch.setattr(night_volume.NightVolumeScheduler, "_sfx_latched_pct",
                        staticmethod(lambda: None))


def test_night_volume_morning_restore_deferred_while_asleep(env, monkeypatch):
    from datetime import datetime
    _night_cfg(monkeypatch, env, "night")
    live_contracts.write_guardian_state("SLEEPING", sleep_locked=True)
    ctl = _RecCtl(cur=0)
    sched = night_volume.NightVolumeScheduler(controller=ctl)
    assert sched.tick(now=datetime(2026, 10, 6, 8, 0)) == "deferred-sleeping"  # noqa: DTZ001
    assert ctl.sets == []                         # PCM / PCM,1 not raised
    # Awake again -> the deferred restore runs.
    live_contracts.write_guardian_state("IDLE")
    assert sched.tick(now=datetime(2026, 10, 6, 8, 1)) == "restored"  # noqa: DTZ001
    assert ctl.sets == [100]


def test_chat_reassert_never_raises_while_sleeping(env):
    g, hook = _asleep(env)
    hook._active = True                           # stale "chat active"
    g._chat_active = lambda: True
    g.CHAT_LIVE_TIMEOUT_S = 0
    g.CHAT_VOLUME_REASSERT_S = 0
    g._volume.calls.clear()
    g._chat_volume_reassert(0.0, g._chat_volume_gen)
    assert g._volume.calls == []


def test_chat_volume_up_is_ignored_while_sleeping(env):
    g, _ = _asleep(env)
    g._volume.calls.clear()
    g._chat_volume_up("test")
    assert g._volume.calls == []
