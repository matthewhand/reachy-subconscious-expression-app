"""Chat holds antenna torque; one release at conversation end (live jitter).

The hold is a once-off ``set_target(antennas=[0,0])``. The servo keeps the
pose; ticks, micro-expressions, and head tracking must not re-send it.
"""
from __future__ import annotations

import inspect

from reachy_subconscious_expression_app.behaviours import antenna as ant
from reachy_subconscious_expression_app.core.schema import MotionDesire
from reachy_subconscious_expression_app.motion.micro import MicroHeadMove
from reachy_subconscious_expression_app.motion.scale import desire_commands_antennas


class _Reachy:
    def __init__(self):
        self.targets = []
        self.gotos = []
        self.disabled = []
        self.antenna_writes = []

    def set_target(self, **kw):
        self.targets.append(dict(kw))
        if kw.get("antennas") is not None:
            self.antenna_writes.append(("set_target", list(kw["antennas"])))

    def goto_target(self, **kw):
        self.gotos.append(dict(kw))
        if kw.get("antennas") is not None:
            self.antenna_writes.append(("goto_target", list(kw["antennas"])))

    def disable_motors(self, ids=None):
        self.disabled.append(list(ids) if ids else ["all"])

    def play_move(self, move, **_k):
        dur = float(getattr(move, "duration", 0.0) or 0.0)
        for t in (0.0, dur / 2.0, dur):
            try:
                head, antennas, body_yaw = move.evaluate(t)
            except Exception:
                return
            self.set_target(head=head, antennas=antennas, body_yaw=body_yaw)


def _track(reachy, yaw=0.1, pitch=-0.05):
    """Mirror ``_chat_track_command``: head + body_yaw, never antennas."""
    reachy.goto_target(head={"yaw": yaw, "pitch": pitch}, body_yaw=None,
                       duration=0.15)


class _Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def _tick(hold, reachy):
    return ant.tick_chat_antenna(
        hold, reachy, conversation_active=True, motors_at_rest=False)


def test_no_release_across_repeated_micro_expressions_during_chat():
    hold = ant.ChatAntennaHold(clock=_Clock())  # frozen: no settle-cut
    r = _Reachy()
    actions = []
    for _ in range(6):
        hold.note_motion_done(conversation_active=True)
        actions.append(ant.tick_chat_antenna(
            hold, r,
            conversation_active=True,
            motors_at_rest=False,
        ))
    assert actions[0] == ant.HOLD
    assert actions[1:] == [ant.NONE] * 5
    assert r.disabled == []
    assert r.targets == [{"antennas": [0.0, 0.0]}]


def test_exactly_one_release_when_conversation_ends():
    hold = ant.ChatAntennaHold(clock=_Clock())  # frozen: no settle-cut
    r = _Reachy()
    hold.note_motion_done(conversation_active=True)
    assert ant.tick_chat_antenna(
        hold, r, conversation_active=True, motors_at_rest=False) == ant.HOLD
    hold.note_motion_done(conversation_active=True)
    assert ant.tick_chat_antenna(
        hold, r, conversation_active=True, motors_at_rest=False) == ant.NONE
    assert ant.tick_chat_antenna(
        hold, r, conversation_active=False, motors_at_rest=False) == ant.RELEASE
    assert ant.tick_chat_antenna(
        hold, r, conversation_active=False, motors_at_rest=False) == ant.NONE
    assert r.disabled == [["left_antenna", "right_antenna"]]


def test_sleep_releases_once_if_chat_was_holding():
    hold = ant.ChatAntennaHold(clock=_Clock())  # frozen: no settle-cut
    r = _Reachy()
    ant.tick_chat_antenna(
        hold, r, conversation_active=True, motors_at_rest=False)
    assert ant.tick_chat_antenna(
        hold, r, conversation_active=True, motors_at_rest=True) == ant.RELEASE
    assert ant.tick_chat_antenna(
        hold, r, conversation_active=False, motors_at_rest=True) == ant.NONE
    assert len(r.disabled) == 1


def test_should_release_at_rest_false_while_chat_is_active(tmp_path, monkeypatch):
    monkeypatch.setattr(ant, "ANTENNA_LISTENING_FILE", tmp_path / "listen")
    monkeypatch.setattr(ant, "HARD_DISABLE", False)
    assert ant.should_release_at_rest(playing=False) is True
    assert ant.should_release_at_rest(
        playing=False, conversation_active=True) is False


def test_hold_is_once_off_not_a_periodic_adjustment():
    hold = ant.ChatAntennaHold(clock=_Clock())  # frozen: no settle-cut
    r = _Reachy()
    assert _tick(hold, r) == ant.HOLD
    for _ in range(50):
        assert _tick(hold, r) == ant.NONE
    assert r.antenna_writes == [("set_target", [0.0, 0.0])]


def test_clip_that_moves_antennas_gets_exactly_one_restore():
    hold = ant.ChatAntennaHold(clock=_Clock())  # frozen: no settle-cut
    r = _Reachy()
    assert _tick(hold, r) == ant.HOLD
    r.set_target(antennas=[0.2, -0.2])  # emotion clip frames
    r.set_target(antennas=[0.1, -0.1])
    hold.note_motion_done(conversation_active=True, antennas_moved=True)
    assert _tick(hold, r) == ant.HOLD
    assert _tick(hold, r) == ant.NONE
    hold_writes = [w for w in r.antenna_writes if w[1] == [0.0, 0.0]]
    assert len(hold_writes) == 2


def test_sixty_second_chat_one_antenna_write_plus_at_most_one_per_clip():
    """10 Hz ticks for 60 s + micros + tracking + 2 clips → 1 + 2 hold writes."""
    hold = ant.ChatAntennaHold(clock=_Clock())  # frozen: no settle-cut
    r = _Reachy()
    holds = []
    n_clips = 2
    clip_at = {200, 400}  # 20 s and 40 s
    ticks = 600  # 60 s * 10 Hz
    holds.append(_tick(hold, r))
    for i in range(1, ticks):
        _track(r, yaw=0.05 * ((i % 7) - 3), pitch=0.02 * ((i % 5) - 2))
        if i % 250 == 0:
            move = MicroHeadMove()
            r.play_move(move)
            hold.note_motion_done(conversation_active=True, antennas_moved=False)
        if i in clip_at:
            r.set_target(antennas=[0.15, -0.15])
            hold.note_motion_done(conversation_active=True, antennas_moved=True)
        holds.append(_tick(hold, r))
    assert holds.count(ant.HOLD) == 1 + n_clips
    assert holds.count(ant.RELEASE) == 0
    hold_pose_writes = [w for w in r.antenna_writes if w[1] == [0.0, 0.0]]
    assert len(hold_pose_writes) == 1 + n_clips
    assert all("antennas" not in g for g in r.gotos)
    micro = MotionDesire(source="ambient", intent="acknowledge",
                         primitives=["micro_head"])
    think = MotionDesire(source="reaction", intent="curious",
                         primitives=["think_head"])
    clip = MotionDesire(source="tool_call", intent="greet", intensity=0.8,
                        primitives=["calming1"])
    assert desire_commands_antennas(micro) is False
    assert desire_commands_antennas(think) is False
    assert desire_commands_antennas(clip) is True


def test_failed_hold_does_not_retry_every_tick():
    hold = ant.ChatAntennaHold(clock=_Clock())  # frozen: no settle-cut

    class _NoSetter:
        pass

    r = _NoSetter()
    assert ant.tick_chat_antenna(
        hold, r, conversation_active=True, motors_at_rest=False) == ant.HOLD
    assert hold.held is True
    assert ant.tick_chat_antenna(
        hold, r, conversation_active=True, motors_at_rest=False) == ant.NONE


def test_second_chat_cycle_can_release_again():
    hold = ant.ChatAntennaHold(clock=_Clock())  # frozen: no settle-cut
    r = _Reachy()
    assert _tick(hold, r) == ant.HOLD
    assert ant.tick_chat_antenna(
        hold, r, conversation_active=False, motors_at_rest=False) == ant.RELEASE
    assert ant.tick_chat_antenna(
        hold, r, conversation_active=False, motors_at_rest=False) == ant.NONE
    assert _tick(hold, r) == ant.HOLD
    assert ant.tick_chat_antenna(
        hold, r, conversation_active=False, motors_at_rest=False) == ant.RELEASE
    assert r.disabled == [
        ["left_antenna", "right_antenna"],
        ["left_antenna", "right_antenna"],
    ]


def test_chat_track_and_think_head_paths_omit_antennas():
    from reachy_subconscious_expression_app.guardian.orchestrator import Guardian
    from reachy_subconscious_expression_app.subconscious import motion_executor as me
    track_src = inspect.getsource(Guardian._chat_track_command)
    assert "antennas=" not in track_src
    assert "antennas =" not in track_src
    think_src = inspect.getsource(me._execute_think_head)
    assert "antennas=" not in think_src
    micro_src = inspect.getsource(me._execute_micro_head)
    assert "antennas=" not in micro_src or "never antennas" in micro_src


# --- #199: the hold must not leave the XL330s powered for the whole chat ---
# Live 2026-10-26: [0, 0] held with torque on made the right antenna hunt
# 0.003-0.014 rad for ~9.5 min of chat (the wobble release_antennas warns
# about). One-off write, ~0.5 s to settle, then torque off.


def _run_chat(hold, r, clock, seconds, *, hz=10):
    actions = []
    for _ in range(int(seconds * hz)):
        actions.append(_tick(hold, r))
        clock.t += 1.0 / hz
    return actions



def test_antenna_power_is_off_a_few_seconds_into_a_chat():
    clock = _Clock()
    hold = ant.ChatAntennaHold(clock=clock)
    r = _Reachy()
    actions = _run_chat(hold, r, clock, 3.0)
    assert actions[0] == ant.HOLD
    assert actions.count(ant.CUT) == 1
    assert r.antenna_writes == [("set_target", [0.0, 0.0])], "still one-off"
    assert r.disabled == [["left_antenna", "right_antenna"]]
    assert hold.powered is False


def test_cut_waits_about_half_a_second_for_the_servo_to_settle():
    clock = _Clock()
    hold = ant.ChatAntennaHold(clock=clock)
    r = _Reachy()
    actions = _run_chat(hold, r, clock, 1.0)
    cut_at = actions.index(ant.CUT) / 10.0
    assert 0.4 <= cut_at <= 0.7
    assert ant.HOLD_SETTLE_S == 0.5


def test_restore_after_a_clip_is_also_cut():
    clock = _Clock()
    hold = ant.ChatAntennaHold(clock=clock)
    r = _Reachy()
    _run_chat(hold, r, clock, 2.0)
    r.set_target(antennas=[0.2, -0.2])  # clip frames re-power the servos
    hold.note_motion_done(conversation_active=True, antennas_moved=True)
    actions = _run_chat(hold, r, clock, 2.0)
    assert actions[0] == ant.HOLD
    assert actions.count(ant.CUT) == 1
    assert len(r.disabled) == 2
    assert hold.powered is False


def test_cut_is_not_repeated_while_the_chat_continues():
    clock = _Clock()
    hold = ant.ChatAntennaHold(clock=clock)
    r = _Reachy()
    actions = _run_chat(hold, r, clock, 60.0)
    assert actions.count(ant.HOLD) == 1 and actions.count(ant.CUT) == 1
    assert len(r.disabled) == 1


def test_no_cut_while_motors_are_paused_or_resting():
    clock = _Clock()
    hold = ant.ChatAntennaHold(clock=clock)
    r = _Reachy()
    assert _tick(hold, r) == ant.HOLD
    clock.t += 1.0
    assert ant.tick_chat_antenna(
        hold, r, conversation_active=True, motors_at_rest=False,
        motor_paused=True) == ant.NONE
    assert r.disabled == []


def test_chat_end_after_cut_still_releases_once():
    clock = _Clock()
    hold = ant.ChatAntennaHold(clock=clock)
    r = _Reachy()
    _run_chat(hold, r, clock, 2.0)
    assert ant.tick_chat_antenna(
        hold, r, conversation_active=False, motors_at_rest=False) == ant.RELEASE
    assert ant.tick_chat_antenna(
        hold, r, conversation_active=False, motors_at_rest=False) == ant.NONE
