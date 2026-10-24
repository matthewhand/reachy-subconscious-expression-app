"""Chat holds antenna torque; one release at conversation end (live jitter)."""
from __future__ import annotations

from reachy_subconscious_expression_app.behaviours import antenna as ant


class _Reachy:
    def __init__(self):
        self.targets = []
        self.disabled = []

    def set_target(self, **kw):
        self.targets.append(dict(kw))

    def disable_motors(self, ids=None):
        self.disabled.append(list(ids) if ids else ["all"])


def test_no_release_across_repeated_micro_expressions_during_chat():
    hold = ant.ChatAntennaHold()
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
    hold = ant.ChatAntennaHold()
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
    hold = ant.ChatAntennaHold()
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
