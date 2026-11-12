"""Issue #60 — a standalone ``enable_motors`` (guardian verb or the WebUI
"Re-enable motors" button) must lift an older / boot-restored e-stop. Only a
``kill_motors`` drained in the SAME request batch drops it. Re-enabling clears
the in-memory and persisted latch, re-arms the wake word, and never stands
Reachy up by itself."""
from __future__ import annotations

import threading

import pytest

from reachy_subconscious_expression_app.behaviours import estop_latch
from reachy_subconscious_expression_app.core import live_contracts as lc
from reachy_subconscious_expression_app.core.queue import DesiresQueue
from reachy_subconscious_expression_app.guardian import orchestrator as orch
from reachy_subconscious_expression_app.guardian.orchestrator import Guardian
from reachy_subconscious_expression_app.subconscious.state_machine import State, StateMachine
from tests.unit.guardian.test_guardian import RecordingHook


class FakeListener:
    def __init__(self):
        self.armed = True

    def pause(self):
        self.armed = False

    def resume(self):
        self.armed = True

    def is_armed(self):
        return self.armed


class FakeSvc:
    def __init__(self):
        self.motors_resting = True
        self.statue_rested = False
        self.cleared = 0
        self.energize = 0

    def clear_estop(self):
        self.cleared += 1

    def request_energize(self):
        self.energize += 1

    def request_kill_motors(self):
        pass


@pytest.fixture
def g(tmp_path, monkeypatch):
    from reachy_subconscious_expression_app.behaviours import listening
    monkeypatch.setattr(listening, "enabled", lambda: True)

    def make(initial=State.IDLE):
        gd = Guardian(state=StateMachine(initial=initial),
                      queue=DesiresQueue(path=tmp_path / "q.jsonl"),
                      conscious=RecordingHook())
        gd._listener = FakeListener()
        return gd
    return make


# ---- the batch filter ------------------------------------------------------

def test_filter_keeps_standalone_enable_while_latched(g):
    gd = g(State.SLEEPING)
    gd.kill_motors("earlier")
    assert gd._motor_estop.is_set()
    batch = [(lc.VERB_ENABLE_MOTORS, None)]
    assert gd._drop_reenable_after_kill(batch, killed_in_batch=False) == batch


def test_filter_drops_enable_when_kill_in_same_batch(g):
    gd = g(State.IDLE)
    batch = [(lc.VERB_ENABLE_MOTORS, None), (lc.VERB_WAKE, "statue")]
    assert gd._drop_reenable_after_kill(batch, killed_in_batch=True) == [
        (lc.VERB_WAKE, "statue")]


class _Harness:
    """One real ``_request_poll_loop`` pass with the real batch filter."""

    REQUEST_POLL_FAST_S = 0.01

    def __init__(self, stop_after: int):
        self._stop = threading.Event()
        self.handled: list[str] = []
        self.stop_after = stop_after
        for name in ("_enforce_conversation_active_only", "_reconcile_statue",
                     "_reconcile_wake_word_sleep_only",
                     "_reconcile_camera_stream", "_reconcile_urgent_notify_wake"):
            setattr(self, name, lambda: None)

    _drop_reenable_after_kill = Guardian._drop_reenable_after_kill

    def _handle_request_verb(self, action, reason, arg=None):
        self.handled.append(action)
        if len(self.handled) >= self.stop_after:
            self._stop.set()


def _run(h):
    t = threading.Thread(target=orch.Guardian._request_poll_loop, args=(h,))
    t.start()
    t.join(5)
    assert not t.is_alive()
    return h.handled


def test_poll_loop_runs_standalone_enable(tmp_path, monkeypatch):
    q = tmp_path / "req.txt"
    monkeypatch.setenv("REACHY_GUARDIAN_REQUEST_FILE", str(q))
    lc.write_guardian_request(lc.VERB_ENABLE_MOTORS, path=q)
    assert _run(_Harness(stop_after=1)) == [lc.VERB_ENABLE_MOTORS]


def test_poll_loop_drops_enable_batched_with_kill(tmp_path, monkeypatch):
    q = tmp_path / "req.txt"
    monkeypatch.setenv("REACHY_GUARDIAN_REQUEST_FILE", str(q))
    lc.write_guardian_request(lc.VERB_ENABLE_MOTORS, path=q)
    lc.write_guardian_request(lc.VERB_KILL_MOTORS, path=q)
    lc.write_guardian_request(lc.VERB_SLEEP_UNLOCK, path=q)
    handled = _run(_Harness(stop_after=2))
    assert handled == [lc.VERB_KILL_MOTORS, lc.VERB_SLEEP_UNLOCK]


# ---- what enable_motors does --------------------------------------------------

def test_enable_alone_clears_memory_and_persisted_latch_and_rearms(g):
    gd = g(State.SLEEPING)
    gd.kill_motors("earlier")
    assert estop_latch.is_latched() and gd._listener.armed is False
    gd._handle_request_verb(lc.VERB_ENABLE_MOTORS, "request")
    assert not gd._motor_estop.is_set()
    assert not estop_latch.latch_file().exists()
    assert gd._listener.armed is True
    st = lc.read_guardian_state()
    assert st["motor_estop"] is False and st["wake_word_armed"] is True
    assert gd.state.current == State.SLEEPING          # still asleep


def test_boot_restored_latch_cleared_by_enable(g):
    estop_latch.latch(reason="kill_motors:previous-boot")
    gd = g(State.IDLE)
    assert gd._restore_persisted_estop() is True
    gd.enable_motors("request")
    assert not gd._motor_estop.is_set()
    assert not estop_latch.is_latched()


def test_enable_awake_does_not_stand_up(g, monkeypatch):
    """Awake in Statue mode: re-enable returns to a rested Statue (wake word
    armed), with no energise / stand-up of its own."""
    gd = g(State.IDLE)
    gd._wait_in_statue = True
    svc = FakeSvc()
    gd._subconscious = svc
    energised: list[str] = []
    monkeypatch.setattr(gd, "_ensure_motors_energized",
                        lambda reason, **k: energised.append(reason) or True)
    gd.kill_motors("operator")
    gd.enable_motors("operator")
    assert svc.cleared == 1
    assert svc.energize == 0 and energised == []
    assert svc.statue_rested is True                   # next wake keeps torso
    assert gd.state.current == State.IDLE
    assert gd._statue is True
    assert gd._listener.armed is True
