"""Issue #54 — guardian mode/motor state machine: sticky e-stop latch, Sleep
always torque-off, look-at cancel on Sleep, chat-track release ownership,
wave-to-chat lifecycle gating, no double chat start on an IDLE re-summon."""

from __future__ import annotations

import threading
import time
from unittest.mock import patch

import pytest

from reachy_subconscious_expression_app.core import live_contracts
from reachy_subconscious_expression_app.core.queue import DesiresQueue
from reachy_subconscious_expression_app.guardian.orchestrator import Guardian
from reachy_subconscious_expression_app.subconscious import motor_state
from reachy_subconscious_expression_app.subconscious.state_machine import State, StateMachine
from tests.unit.guardian.test_guardian import RecordingHook

ORCH = "reachy_subconscious_expression_app.guardian.orchestrator"


class _NoStartThread:
    """threading.Thread stand-in: records, never runs (no real subconscious)."""

    def __init__(self, *a, target=None, name=None, **k):
        self.name = name

    def start(self):
        pass

    def is_alive(self):
        return False

    def join(self, timeout=None):
        pass


class FakeHandle:
    def __init__(self):
        self.calls: list = []

    def disable_motors(self, ids=None):
        self.calls.append("disable" if ids is None else "disable_ids")

    def goto_sleep(self):
        self.calls.append("goto_sleep")

    def cancel_move(self):
        self.calls.append("cancel")

    def goto_target(self, *a, **k):
        self.calls.append(("goto", k.get("body_yaw", "DEFAULT")))


class FakeListener:
    def __init__(self):
        self.armed = True

    def pause(self):
        self.armed = False

    def resume(self):
        self.armed = True

    def is_armed(self):
        return self.armed


@pytest.fixture
def g(tmp_path):
    def make(initial=State.IDLE):
        return Guardian(state=StateMachine(initial=initial),
                        queue=DesiresQueue(path=tmp_path / "q.jsonl"),
                        conscious=RecordingHook())
    return make


# ---- #1 sticky e-stop latch -------------------------------------------------

def test_wake_word_after_kill_does_not_clear_estop(g):
    gd = g(State.SLEEPING)
    gd.kill_motors("operator")
    with patch(f"{ORCH}.threading.Thread", _NoStartThread):
        gd._on_wake_event("okay_nabu", 0.99)
    assert gd._motor_estop.is_set()
    assert gd.state.current == State.SLEEPING        # ignored outright


def test_deliberate_wake_keeps_estop_and_respawn_inherits_latch(g):
    gd = g(State.SLEEPING)
    gd.kill_motors("operator")
    with patch(f"{ORCH}.threading.Thread", _NoStartThread):
        assert gd.wake("webui", start_conversation=False, deliberate=True)
    assert gd._motor_estop.is_set()
    assert gd.state.current != State.SLEEPING
    assert gd._subconscious is not None
    assert gd._subconscious._estop_latched is True   # comes up torque-off


def test_guard_word_under_estop_refused(g):
    gd = g(State.SLEEPING)
    gd.kill_motors("operator")
    with patch(f"{ORCH}.threading.Thread", _NoStartThread):
        gd._handle_guard_wake("hey_jarvis", force=True)
    assert not gd._guard_mode_active
    assert gd._subconscious is None


def test_simulate_wake_suppressed_under_estop(g):
    gd = g(State.SLEEPING)
    gd.kill_motors("operator")
    with patch(f"{ORCH}.threading.Thread", _NoStartThread):
        gd._handle_request_verb(live_contracts.VERB_SIMULATE_WAKE, arg="okay_nabu")
    assert gd.state.current == State.SLEEPING


def test_wake_word_disarmed_while_estopped_even_in_sleep(g):
    gd = g(State.SLEEPING)
    gd._listener = FakeListener()
    assert gd._wake_word_allowed() is True
    gd.kill_motors("operator")
    assert gd._wake_word_allowed() is False
    assert gd._listener.armed is False
    gd._arm_wake_word()
    assert gd._listener.armed is False


def test_enable_motors_verb_clears_latch_and_rearms(g, monkeypatch):
    from reachy_subconscious_expression_app.behaviours import listening
    monkeypatch.setattr(listening, "enabled", lambda: True)
    gd = g(State.SLEEPING)
    gd._listener = FakeListener()
    gd.kill_motors("operator")
    gd._handle_request_verb(live_contracts.VERB_ENABLE_MOTORS)
    assert not gd._motor_estop.is_set()
    assert gd._listener.armed is True
    st = live_contracts.read_guardian_state()
    assert st["motor_estop"] is False


def test_estop_published_to_guardian_state(g):
    gd = g(State.IDLE)
    gd.kill_motors("operator")
    assert live_contracts.read_guardian_state()["motor_estop"] is True


def test_enable_motors_awake_does_not_energise(g):
    """Issue #60: re-enable clears the latch but never stands Reachy up."""
    gd = g(State.IDLE)

    class Svc:
        motors_resting = True
        cleared = energize = 0

        def clear_estop(self):
            Svc.cleared += 1

        def request_energize(self):
            Svc.energize += 1

        def request_kill_motors(self):
            pass

    gd._subconscious = Svc()
    gd.kill_motors("operator")
    gd.enable_motors("operator")
    assert Svc.cleared == 1 and Svc.energize == 0
    assert gd._subconscious.statue_rested is True


def test_missing_verbs_now_defined():
    for v in ("VERB_NUDGE", "VERB_RESET_HEAD", "VERB_ENABLE_MOTORS",
              "VERB_SLEEP_UNLOCK"):
        assert getattr(live_contracts, v) in live_contracts.KNOWN_VERBS


# ---- #2/#3 Sleep always ends torque-off + publishes rest --------------------

def test_sleep_torque_off_on_shared_handle_even_when_paused(g):
    gd = g(State.IDLE)
    fake = FakeHandle()
    gd._reachy = fake
    gd._look_at_busy = True                       # would skip the svc disable
    motor_state.write_motor_wake()
    assert gd.sleep("test")
    assert "disable" in fake.calls
    assert motor_state.read_state()["motors_at_rest"] is True


def test_sleep_cancels_and_joins_look_at(g):
    gd = g(State.IDLE)
    gd._reachy = FakeHandle()
    exited = threading.Event()

    def fake_look_at():
        gd._look_at_busy = True
        while not gd._look_at_cancel.is_set():
            time.sleep(0.01)
        gd._look_at_busy = False
        exited.set()

    t = threading.Thread(target=fake_look_at, daemon=True)
    gd._look_at_thread = t
    t.start()
    time.sleep(0.05)
    assert gd.sleep("test")
    assert exited.is_set()
    assert gd._look_at_busy is False


def test_look_at_writers_gated_after_cancel(g):
    gd = g(State.IDLE)
    fake = FakeHandle()
    gd._reachy = fake
    gd._look_at_cancel.set()
    assert gd._look_at_goto(0.2, "level") is False
    assert not [c for c in fake.calls if isinstance(c, tuple)]


# ---- #8 chat-track release must not fight the new owner --------------------

def test_chat_track_release_dropped_when_guard_owns_motors(g):
    gd = g(State.IDLE)
    fake = FakeHandle()
    gd._reachy = fake
    gd._tracker.body = 30.0                       # left turned by a chat
    gd._track_hold_until = 0.0
    gd._guard_mode_active = True
    gd._chat_track_release()
    assert not gd._tracker.engaged                # forgotten…
    assert not [c for c in fake.calls if isinstance(c, tuple)]   # …not driven


# ---- #9 wave-to-chat serialised + gated -----------------------------------

def test_wave_start_chat_refused_when_sleeping(g):
    gd = g(State.SLEEPING)
    gd._wave_start_chat()
    assert "start" not in gd.conscious.events


def test_wave_start_chat_refused_under_estop(g):
    gd = g(State.IDLE)
    gd.kill_motors("operator")
    gd._wave_start_chat()
    assert "start" not in gd.conscious.events


def test_idle_resummon_starts_conversation_once(g):
    gd = g(State.IDLE)
    calls = []
    orig = gd._start_conversation

    def counting(*, reason=""):
        calls.append(reason)
        return orig(reason=reason)

    gd._start_conversation = counting
    gd._handle_expressive_chat_wake("okay_nabu", 0.9)
    assert len(calls) == 1, calls


# ---- #6 Statue rest eligibility ---------------------------------------------

def test_statue_rest_eligible_only_waiting_in_statue(g):
    gd = g(State.IDLE)
    gd._statue = True
    assert gd._statue_rest_eligible() is True
    gd._look_at_busy = True
    assert gd._statue_rest_eligible() is False
    gd._look_at_busy = False
    gd.state.transition(State.LISTENING, reason="t")
    assert gd._statue_rest_eligible() is False


def test_ensure_motors_energized_never_under_estop(g):
    gd = g(State.IDLE)

    class Svc:
        motors_resting = True
        n = 0

        def request_energize(self):
            Svc.n += 1

        def request_kill_motors(self):
            pass

    gd._subconscious = Svc()
    gd.kill_motors("x")
    assert gd._ensure_motors_energized("wave") is False
    assert Svc.n == 0


def test_reenable_in_same_batch_as_kill_is_dropped(g):
    gd = g(State.IDLE)
    batch = live_contracts.prioritise_requests([
        (live_contracts.VERB_ENABLE_MOTORS, None),
        (live_contracts.VERB_KILL_MOTORS, None),
        (live_contracts.VERB_WAKE, "statue"),
    ])
    assert batch[0][0] == live_contracts.VERB_KILL_MOTORS
    gd._handle_request_verb(*batch.pop(0))
    rest = gd._drop_reenable_after_kill(batch, killed_in_batch=True)
    assert rest == [(live_contracts.VERB_WAKE, "statue")]
    assert gd._motor_estop.is_set()
    # Without a latched e-stop the batch is untouched.
    gd2 = g(State.IDLE)
    b2 = [(live_contracts.VERB_ENABLE_MOTORS, None)]
    assert gd2._drop_reenable_after_kill(b2, killed_in_batch=False) == b2


@pytest.mark.parametrize(("queued", "status"), [(True, "pending"), (False, "failed")])
def test_guard_look_at_distinguishes_queued_from_failed(g, monkeypatch, queued, status):
    from reachy_subconscious_expression_app.core import live_contracts

    gd = g()
    gd._guard_mode_active = True
    gd._reachy = object()
    replies = []
    monkeypatch.setattr(live_contracts, "write_look_at_request", lambda query: queued)
    monkeypatch.setattr(live_contracts, "write_look_at_result", replies.append)

    gd._handle_look_at_verb("chair")

    assert len(replies) == 1
    assert replies[0]["ok"] is False
    assert replies[0]["accepted"] is queued
    assert replies[0]["status"] == status
