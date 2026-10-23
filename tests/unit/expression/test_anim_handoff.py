"""Engaged + lock-on gate for subconscious animations, and tracking handoff.

Animations (expression LLM / micro-expression) must not run while unengaged
(Statue, sleep, idle, noise-woken with no chat, wave-sampling) or before the
tracker has held a face/person steadily. Tracking motor output pauses for
the animation, vision keeps seeing the target, then a smooth restore.
"""

from __future__ import annotations

import math

import pytest

from reachy_subconscious_expression_app.behaviours.chat_tracking import (
    ChatTracker,
    Target,
)
from reachy_subconscious_expression_app.core.queue import DesiresQueue
from reachy_subconscious_expression_app.core.schema import MotionDesire
from reachy_subconscious_expression_app.expression.anim_handoff import (
    AnimHandoff,
    evaluate_gate,
    mark_user_turn,
    user_turn_age_s,
)
from reachy_subconscious_expression_app.subconscious.expression_llm import (
    ExpressionLLM,
)
from reachy_subconscious_expression_app.subconscious.state_machine import (
    State,
    StateMachine,
)


def _gate(**kw):
    base = dict(
        chat_active=True,
        user_turn_age_s=5.0,
        speaking=False,
        statue=False,
        sleeping=False,
        idle=False,
        wave_sampling=False,
        lock_held_s=2.0,
        lock_error_deg=3.0,
    )
    base.update(kw)
    return evaluate_gate(**base)


def test_no_animation_when_not_engaged():
    assert _gate(chat_active=False, idle=True).allow is False
    assert _gate(statue=True, chat_active=False).allow is False
    assert _gate(sleeping=True, chat_active=False).allow is False
    assert _gate(wave_sampling=True, chat_active=False).allow is False
    assert _gate(user_turn_age_s=99.0, speaking=False).allow is False


def test_speaking_counts_as_engaged_without_recent_turn():
    g = _gate(user_turn_age_s=99.0, speaking=True)
    assert g.engaged is True and g.allow is True


def test_no_animation_without_a_lock():
    assert _gate(lock_held_s=0.4, lock_error_deg=2.0).allow is False
    assert _gate(lock_held_s=3.0, lock_error_deg=20.0).allow is False


def test_lock_defaults_are_1_5s_and_error_threshold():
    assert _gate(lock_held_s=1.49).locked is False
    assert _gate(lock_held_s=1.5, lock_error_deg=8.0).locked is True


def test_tracking_paused_then_restored_around_animation():
    clock = {"t": 100.0}
    h = AnimHandoff(cooldown_s=8.0, clock=lambda: clock["t"])
    gate = _gate()
    assert h.start(2.5, gate) is True
    assert h.playing is True
    assert h.motors_paused() is True
    clock["t"] = 101.0
    assert h.motors_paused() is True
    clock["t"] = 102.6
    assert h.motors_paused() is False
    h.finish()
    assert h.playing is False
    assert h.motors_paused() is False


def test_abort_on_sleep_leaves_tracking_paused():
    clock = {"t": 10.0}
    h = AnimHandoff(clock=lambda: clock["t"])
    assert h.start(4.0, _gate()) is True
    h.abort("sleep")
    assert h.playing is False
    assert h.aborted_reason == "sleep"
    # Sleep/Statue/e-stop own the motors: do not resume tracking.
    assert h.motors_paused() is True
    h.clear()
    assert h.motors_paused() is False


def test_abort_with_no_animation_does_not_latch_pause():
    h = AnimHandoff()
    h.abort("statue")
    assert h.motors_paused() is False


def test_cooldown_honoured():
    clock = {"t": 0.0}
    h = AnimHandoff(cooldown_s=8.0, clock=lambda: clock["t"])
    assert h.start(1.0, _gate()) is True
    clock["t"] = 1.0
    h.finish()
    clock["t"] = 4.0
    assert h.start(1.0, _gate()) is False
    clock["t"] = 9.1
    assert h.start(1.0, _gate()) is True


def test_never_two_animations_at_once():
    h = AnimHandoff(cooldown_s=0.0)
    assert h.start(2.0, _gate()) is True
    assert h.start(2.0, _gate()) is False


def test_expression_llm_closed_when_anim_gate_closed(tmp_path):
    sm = StateMachine(initial=State.IDLE)
    sm.transition(State.LISTENING)
    sm.transition(State.THINKING)
    sm.transition(State.SPEAKING)
    q = DesiresQueue(path=tmp_path / "d.jsonl")
    ex = ExpressionLLM(
        state=sm, queue=q, t_quiet_s=0, t_throttle_s=0,
        anim_gate_fn=lambda: False,
        llm=lambda h, p: MotionDesire(intent="amused", source="ambient",
                                      primitives=["head_nod"]),
    )
    assert ex.is_gated_open() is False
    assert ex.step() is None
    assert q.drain() == []


def test_expression_llm_open_when_anim_gate_allows(tmp_path):
    sm = StateMachine(initial=State.IDLE)
    sm.transition(State.LISTENING)
    sm.transition(State.THINKING)
    sm.transition(State.SPEAKING)
    q = DesiresQueue(path=tmp_path / "d.jsonl")
    desire = MotionDesire(intent="amused", source="ambient",
                          primitives=["head_nod"])
    ex = ExpressionLLM(
        state=sm, queue=q, t_quiet_s=0, t_throttle_s=0,
        anim_gate_fn=lambda: True,
        llm=lambda h, p: desire,
    )
    assert ex.is_gated_open() is True
    assert ex.step() is not None
    assert q.drain()[0].source == "ambient"


def test_tracker_observe_builds_lock_without_a_motor_command():
    tr = ChatTracker()
    now = 0.0
    for i in range(8):
        now = i * 0.3
        cmd = tr.observe(Target(0.05, 0.02, "face"), now)
        assert cmd is None
    assert tr.lock_held_s(now) >= 1.5
    assert tr.lock_error_deg < 8.0
    assert tr.is_locked(now) is True


def test_tracker_lost_target_clears_lock():
    tr = ChatTracker()
    for i in range(8):
        tr.observe(Target(0.04, 0.02, "face"), i * 0.3)
    tr.observe(None, 5.0)
    assert tr.is_locked(5.0) is False
    assert math.isinf(tr.lock_error_deg)


def test_chat_track_tick_pauses_motors_but_keeps_vision(monkeypatch, tmp_path):
    from reachy_subconscious_expression_app.core.queue import DesiresQueue
    from reachy_subconscious_expression_app.guardian.orchestrator import Guardian
    from reachy_subconscious_expression_app.subconscious.state_machine import (
        State, StateMachine,
    )
    from tests.unit.guardian.test_wave_wiring import _Hook, _Reachy

    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=DesiresQueue(path=tmp_path / "d.jsonl"),
                 conscious=_Hook(), reachy=_Reachy())
    g._anim_handoff.start(3.0, _gate())
    seen = []

    def grab():
        seen.append(1)
        return [(320.0, 200.0, 0.9)] + [(0.0, 0.0, 0.0)] * 16, 640, 480

    monkeypatch.setattr(g, "_chat_track_grab", grab)
    sent = []
    monkeypatch.setattr(g, "_chat_track_command", lambda cmd: sent.append(cmd))
    assert g._chat_track_tick(now=1.0) == "paused"
    assert seen == [1]
    assert sent == []


def test_listening_off_does_not_freeze_animation_antenna_writes(tmp_path, monkeypatch):
    from reachy_subconscious_expression_app.behaviours import antenna
    monkeypatch.setattr(antenna, "ANTENNA_LISTENING_FILE", tmp_path / "listen")
    monkeypatch.setattr(antenna, "ANTENNA_WRITES_FILE", tmp_path / "writes")
    antenna.set_enabled(False)
    assert antenna.enabled() is False
    assert antenna.allow_writes() is True


def test_user_turn_stamp_resets_engagement_clock(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_USER_TURN_FILE", str(tmp_path / "turn.ts"))
    assert user_turn_age_s() == float("inf")
    mark_user_turn()
    assert user_turn_age_s() < 1.0
    from reachy_subconscious_expression_app.expression.anim_handoff import user_turn_file
    assert tmp_path in user_turn_file().parents or user_turn_file().parent == tmp_path


def test_tracking_resumes_after_sleep_wake_and_statue_cycle(tmp_path, monkeypatch):
    from reachy_subconscious_expression_app.core.queue import DesiresQueue
    from reachy_subconscious_expression_app.guardian.orchestrator import Guardian
    from reachy_subconscious_expression_app.subconscious.state_machine import (
        State, StateMachine,
    )
    from tests.unit.guardian.test_wave_wiring import _Hook, _Reachy

    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=DesiresQueue(path=tmp_path / "d.jsonl"),
                 conscious=_Hook(), reachy=_Reachy())
    for name in (
        "_spawn_subconscious", "_stop_subconscious", "_ensure_torque_off",
        "_arm_wake_word", "_disarm_wake_word", "_stop_conversation",
        "_start_conversation", "_prepare_wakeword_budget",
        "_prepare_vision_budget", "_amp_remember",
        "_start_volume_fade_to_silence", "_engage_sleep_sensitivity",
        "_clear_sleep_sensitivity", "_cancel_look_at", "_publish_state",
        "_restore_volume_on_wake", "_ensure_motors_energized",
        "_enqueue_wake_ack_flick", "_prepare_statue_budget",
        "_notify_wave_loop", "_set_pose_coexist", "_wave_on_view_change",
    ):
        setattr(g, name, lambda *a, **k: None)
    assert g._anim_handoff.motors_paused() is False
    assert g.sleep(reason="test", lock=False) is True
    assert g._anim_handoff.motors_paused() is False
    assert g.wake(reason="test", start_conversation=False, deliberate=True)
    assert g._anim_handoff.motors_paused() is False
    g._enter_statue("test")
    assert g._anim_handoff.motors_paused() is False
    g._leave_statue("chat")
    assert g._anim_handoff.motors_paused() is False
    sent = []
    monkeypatch.setattr(g, "_chat_track_command", lambda cmd: sent.append(cmd))
    monkeypatch.setattr(
        g, "_chat_track_grab",
        lambda: ([(320.0, 200.0, 0.9)] + [(0.0, 0.0, 0.0)] * 16, 640, 480))
    assert g._chat_track_tick(now=1.0) != "paused"


def test_sleep_aborts_live_handoff_on_guardian(tmp_path, monkeypatch):
    from reachy_subconscious_expression_app.core.queue import DesiresQueue
    from reachy_subconscious_expression_app.guardian.orchestrator import Guardian
    from reachy_subconscious_expression_app.subconscious.state_machine import (
        State, StateMachine,
    )
    from tests.unit.guardian.test_wave_wiring import _Hook, _Reachy

    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=DesiresQueue(path=tmp_path / "d.jsonl"),
                 conscious=_Hook(), reachy=_Reachy())
    g._spawn_subconscious = lambda: None
    g._stop_subconscious = lambda: None
    g._ensure_torque_off = lambda *a, **k: None
    g._arm_wake_word = lambda: None
    g._disarm_wake_word = lambda: None
    g._stop_conversation = lambda **k: None
    g._prepare_wakeword_budget = lambda: None
    g._amp_remember = lambda: None
    g._start_volume_fade_to_silence = lambda: None
    g._engage_sleep_sensitivity = lambda: None
    g._cancel_look_at = lambda *_a: None
    g._publish_state = lambda *a, **k: None
    g._anim_handoff.start(5.0, _gate())
    assert g.sleep(reason="test", lock=False) is True
    assert g._anim_handoff.aborted_reason == "sleep"
    assert g._anim_handoff.motors_paused() is True
