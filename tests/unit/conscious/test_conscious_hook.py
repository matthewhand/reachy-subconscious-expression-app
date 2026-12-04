"""M62 — InProcessConsciousHook: conv loop in a thread, not systemd."""

from __future__ import annotations

import threading
import time
from unittest.mock import MagicMock

import pytest

import reachy_subconscious_expression_app.conscious.hook as hook_mod
from reachy_subconscious_expression_app.conscious.hook import InProcessConsciousHook


@pytest.fixture(autouse=True)
def _head_already_awake(monkeypatch):
    """Most hook tests don't exercise the cradle gate — report the head as
    already up so the conv-thread's _wait_for_awake_posture returns at once.
    The dedicated gate tests below re-patch this."""
    from reachy_subconscious_expression_app.subconscious import motor_state
    monkeypatch.setattr(motor_state, "read_state",
                        lambda *a, **k: {"motors_at_rest": False})


class _FakeConvManager:
    """Stand-in ConvManager whose run() blocks until stop_event is set."""

    instances: list["_FakeConvManager"] = []

    def __init__(self, *, reachy, queue, stop_event, settings_app=None,
                 instance_path=None):
        self.reachy = reachy
        self.queue = queue
        self.stop_event = stop_event
        self.ran = threading.Event()
        _FakeConvManager.instances.append(self)

    def run(self):
        self.ran.set()
        self.stop_event.wait()


def _hook(monkeypatch):
    _FakeConvManager.instances = []
    monkeypatch.setattr(hook_mod, "ConvManager", _FakeConvManager)
    return InProcessConsciousHook(reachy=MagicMock(), queue=MagicMock(),
                                  join_timeout_s=2.0)


def test_start_spins_thread_and_is_active(monkeypatch):
    h = _hook(monkeypatch)
    assert h.is_active() is False
    h.start()
    assert _FakeConvManager.instances[0].ran.wait(timeout=2.0)
    assert h.is_active() is True
    h.stop()
    assert h.is_active() is False


def test_double_start_is_idempotent(monkeypatch):
    h = _hook(monkeypatch)
    h.start()
    _FakeConvManager.instances[0].ran.wait(timeout=2.0)
    h.start()  # second start while alive -> ignored
    assert len(_FakeConvManager.instances) == 1
    h.stop()


def test_start_restarts_zombie_session(monkeypatch, tmp_path):
    """Thread alive but no conv-alive heartbeat past grace → restart."""
    monkeypatch.setenv("REACHY_CONV_ALIVE_FILE", str(tmp_path / "conv-alive"))
    monkeypatch.setattr(hook_mod, "_START_GRACE_S", 0.05)
    h = _hook(monkeypatch)
    h.start()
    _FakeConvManager.instances[0].ran.wait(timeout=2.0)
    time.sleep(0.08)
    h.start()
    assert len(_FakeConvManager.instances) == 2
    h.stop()


def test_stop_when_not_running_is_safe(monkeypatch):
    h = _hook(monkeypatch)
    h.stop()  # must not raise
    assert h.is_active() is False


def test_stop_sets_event_and_joins(monkeypatch):
    h = _hook(monkeypatch)
    h.start()
    mgr = _FakeConvManager.instances[0]
    mgr.ran.wait(timeout=2.0)
    h.stop()
    assert mgr.stop_event.is_set()


def test_crash_in_run_is_swallowed(monkeypatch):
    _FakeConvManager.instances = []

    class _Boom:
        def __init__(self, **k):
            self.stop_event = k["stop_event"]

        def run(self):
            raise RuntimeError("conv crash")

    monkeypatch.setattr(hook_mod, "ConvManager", _Boom)
    h = InProcessConsciousHook(reachy=MagicMock(), queue=MagicMock())
    h.start()
    # With guarded retry loop (keeps conscious thread alive on transient crash),
    # the thread stays active after crash (so is_active stays True to callers).
    # Give a moment for the except+retry sleep path to run, assert still active.
    time.sleep(0.2)
    assert h.is_active() is True
    # stop() must cleanly stop it
    h.stop()
    assert h.is_active() is False


# ---- cradle gate: hold the conversation until the head is awake ------------

def test_conv_held_until_awake_posture(monkeypatch):
    """run() (realtime engage) must NOT fire while the head is still docked
    (motors_at_rest True); it proceeds the instant the head reaches awake."""
    from reachy_subconscious_expression_app.subconscious import motor_state
    state = {"motors_at_rest": True}  # docked in the sleeping cradle
    monkeypatch.setattr(motor_state, "read_state", lambda *a, **k: dict(state))
    monkeypatch.setattr(hook_mod, "_AWAKE_POSTURE_TIMEOUT_S", 5.0)
    h = _hook(monkeypatch)
    h.start()
    mgr = _FakeConvManager.instances[0]
    # still docked → conversation must be held
    assert mgr.ran.wait(timeout=0.5) is False
    # head reaches the awake posture → conversation engages
    state["motors_at_rest"] = False
    assert mgr.ran.wait(timeout=2.0) is True
    h.stop()


def test_conv_proceeds_after_posture_timeout(monkeypatch):
    """A subconscious that never energises must not wedge conversation forever
    — the bounded wait gives up and engages anyway."""
    from reachy_subconscious_expression_app.subconscious import motor_state
    monkeypatch.setattr(motor_state, "read_state",
                        lambda *a, **k: {"motors_at_rest": True})
    monkeypatch.setattr(hook_mod, "_AWAKE_POSTURE_TIMEOUT_S", 0.3)
    h = _hook(monkeypatch)
    h.start()
    mgr = _FakeConvManager.instances[0]
    assert mgr.ran.wait(timeout=2.0) is True  # engaged despite never-awake
    h.stop()


def test_stop_during_posture_wait_never_engages(monkeypatch):
    mgr = MagicMock(stop_event=threading.Event())
    hook = _hook(monkeypatch)

    def cancel_during_posture_wait(manager):
        manager.stop_event.set()

    monkeypatch.setattr(hook, "_wait_for_awake_posture", cancel_during_posture_wait)
    hook._run_guarded(mgr)
    mgr.run.assert_not_called()


@pytest.mark.parametrize("startup_raises", [False, True])
@pytest.mark.parametrize("stop_during_backoff", [False, True])
def test_startup_failure_retries_or_honors_stop(
    monkeypatch, startup_raises, stop_during_backoff
):
    waits = []
    attempts = []

    class FakeBackoffEvent(threading.Event):
        def wait(self, timeout=None):
            waits.append(timeout)
            if stop_during_backoff:
                self.set()
            return self.is_set()

    stop_event = FakeBackoffEvent()

    def run():
        attempts.append(True)
        if len(attempts) == 1:
            if startup_raises:
                raise RuntimeError("synthetic session.update rejected")
            return
        stop_event.set()

    def reject_uninterruptible_backoff(_):
        pytest.fail("retry must wait on the stop event")

    mgr = MagicMock(stop_event=stop_event)
    mgr.run.side_effect = run
    hook = _hook(monkeypatch)
    monkeypatch.setattr(hook, "_wait_for_awake_posture", lambda _: None)
    monkeypatch.setattr(hook_mod.time, "sleep", reject_uninterruptible_backoff)
    hook._run_guarded(mgr)

    assert waits == [5]
    assert len(attempts) == (1 if stop_during_backoff else 2)


# Safety regression (2026-11-01): a timed-out conv loop must not be orphaned.
def test_stop_timeout_forces_pipecat_cleanup_and_waits_for_exit(monkeypatch):
    from reachy_subconscious_expression_app.conversation import pipecat_client

    release = threading.Event()
    entered = threading.Event()

    class _Wedged:
        def __init__(self, **kwargs):
            self.stop_event = kwargs["stop_event"]

        def run(self):
            entered.set()
            release.wait(timeout=3.0)

    forced = []
    monkeypatch.setattr(hook_mod, "ConvManager", _Wedged)
    monkeypatch.setattr(
        pipecat_client, "force_close_from_guardian",
        lambda: (forced.append(True), release.set()), raising=False,
    )
    h = InProcessConsciousHook(reachy=MagicMock(), queue=MagicMock(),
                               join_timeout_s=0.5)
    h.start()
    assert entered.wait(1.0)
    try:
        h.stop()
        assert forced == [True]
        assert not h.is_active()
    finally:
        release.set()
        h.stop()


def test_stop_timeout_does_not_orphan_unresponsive_thread(monkeypatch):
    release = threading.Event()
    entered = threading.Event()
    instances = []

    class _Wedged:
        def __init__(self, **kwargs):
            self.stop_event = kwargs["stop_event"]
            instances.append(self)

        def run(self):
            entered.set()
            release.wait(timeout=3.0)

    from reachy_subconscious_expression_app.conversation import pipecat_client
    monkeypatch.setattr(hook_mod, "ConvManager", _Wedged)
    monkeypatch.setattr(pipecat_client, "force_close_from_guardian",
                        lambda: None, raising=False)
    h = InProcessConsciousHook(reachy=MagicMock(), queue=MagicMock(),
                               join_timeout_s=0.02)
    h.start()
    assert entered.wait(1.0)
    try:
        h.stop()
        assert h.is_active() is True  # Never report a live zombie as stopped.
        h.start()
        assert len(instances) == 1  # No overlapping conv while old one is live.
    finally:
        release.set()
        if h._thread is not None:
            h._thread.join(timeout=1.0)
        h.stop()


def test_two_starts_during_zombie_join_never_overlap(monkeypatch):
    """An interleaving start must not steal an old thread during its join."""
    release = threading.Event()
    entered = threading.Event()
    instances = []

    class _Wedged:
        def __init__(self, **kwargs):
            self.stop_event = kwargs["stop_event"]
            instances.append(self)

        def run(self):
            entered.set()
            release.wait(2.0)

    monkeypatch.setattr(hook_mod, "ConvManager", _Wedged)
    monkeypatch.setattr(hook_mod, "_START_GRACE_S", 0)
    h = InProcessConsciousHook(reachy=MagicMock(), queue=MagicMock(),
                               join_timeout_s=0.2)
    monkeypatch.setattr(h, "_session_is_live", lambda: False)
    h.start()
    assert entered.wait(1.0)
    old_thread = h._thread
    joiner = threading.Thread(target=h.start, daemon=True)
    try:
        joiner.start()
        assert instances[0].stop_event.wait(1.0)
        h.start()  # interleaves with the original restarts join
        assert len(instances) == 1
        assert h._thread is old_thread
        joiner.join(timeout=1.0)
        assert not joiner.is_alive()
        assert h.is_active()
    finally:
        release.set()
        if old_thread is not None:
            old_thread.join(timeout=1.0)
        joiner.join(timeout=1.0)
        h.stop()
