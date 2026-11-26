"""Issue #259 — antennas show the listening state in Sleep and Statue.

Reachy's LEFT antenna = wake word listening, RIGHT antenna = noise wake
listening. Both 100% down = not listening. Other modes keep antennas up.
SDK antenna order is ``[right, left]`` radians.
"""
from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.behaviours import antenna_indicator as ai

UP = [ai.RIGHT_UP, ai.LEFT_UP]


# ---- angles match the Reachy Mini SDK constants ------------------------------

def test_angles_are_the_sdk_home_and_sleep_fold():
    # reachy_mini.INIT_ANTENNAS_JOINT_POSITIONS / SLEEP_ANTENNAS_JOINT_POSITIONS
    assert [ai.RIGHT_UP, ai.LEFT_UP] == pytest.approx([-0.1745, 0.1745])
    assert [ai.RIGHT_DOWN, ai.LEFT_DOWN] == pytest.approx([-3.05, 3.05])


# ---- every Sleep/Statue x listening combination -------------------------------

@pytest.mark.parametrize("mode", ["sleep", "statue", "statue_rest"])
@pytest.mark.parametrize("wake,noise,expect", [
    (False, False, [ai.RIGHT_DOWN, ai.LEFT_DOWN]),   # not listening: both down
    (True, False, [ai.RIGHT_DOWN, ai.LEFT_UP]),      # wake word: left up
    (False, True, [ai.RIGHT_UP, ai.LEFT_DOWN]),      # noise: right up
    (True, True, [ai.RIGHT_UP, ai.LEFT_UP]),         # both: both up
])
def test_indicator_modes_show_listening(mode, wake, noise, expect):
    assert ai.target_for(mode, wake_listening=wake,
                         noise_listening=noise) == pytest.approx(expect)


@pytest.mark.parametrize("mode", ["active", "chat", "guard", "puppet",
                                  "unknown", "", None])
@pytest.mark.parametrize("wake,noise", [(False, False), (True, False),
                                        (False, True), (True, True)])
def test_other_modes_never_park_antennas_down(mode, wake, noise):
    # The indicator does not command other modes: their awake motion keeps
    # the antennas up (SDK home). It must never return a "down" target.
    assert ai.target_for(mode, wake_listening=wake,
                         noise_listening=noise) is None
    assert ai.AWAKE_POSE == pytest.approx(UP)


def test_describe_names_each_antenna():
    d = ai.describe([ai.RIGHT_DOWN, ai.LEFT_UP])
    assert d == {"left": "up", "right": "down"}
    assert ai.describe(None) is None


# ---- reading the live pose ---------------------------------------------------

def test_classify_up_down_and_between():
    assert ai.classify([ai.RIGHT_UP, ai.LEFT_UP]) == ("up", "up")
    assert ai.classify([ai.RIGHT_DOWN, ai.LEFT_DOWN]) == ("down", "down")
    assert ai.classify([0.0, 0.0]) == ("up", "up")           # vertical
    assert ai.classify([-0.8, 0.8]) == ("between", "between")
    assert ai.classify(None) is None
    assert ai.classify([1.0]) is None


def test_obstructed_fold_still_counts_as_down():
    # Live Reachy (head left rolled by the Statue peek): the fold stalled at
    # about [-1.80, 2.60] rad. That is clearly down, not a retry loop.
    assert ai.classify([-1.804, 2.599]) == ("down", "down")
    assert ai.matches([-1.804, 2.599], [ai.RIGHT_DOWN, ai.LEFT_DOWN])
    # Head in its sleep pose: the fold stalled at about [-2.22, 2.01].
    assert ai.classify([-2.22, 2.006]) == ("down", "down")
    # Statue peek (32 degree yaw): the right antenna stalled at -1.448.
    assert ai.matches([-1.448, 0.163], [ai.RIGHT_DOWN, ai.LEFT_UP])


def test_matches_requires_each_antenna_state():
    tgt = [ai.RIGHT_DOWN, ai.LEFT_UP]
    assert ai.matches([-3.0, 0.2], tgt)
    assert not ai.matches([-0.1, 0.2], tgt)                  # right still up
    assert not ai.matches(None, tgt)


# ---- reconcile controller ----------------------------------------------------

class _Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def _ctrl():
    clk = _Clock()
    return ai.IndicatorController(clock=clk, backoff_s=(10.0, 30.0)), clk


DOWN = [ai.RIGHT_DOWN, ai.LEFT_DOWN]
WAKE = [ai.RIGHT_DOWN, ai.LEFT_UP]


def test_no_move_when_live_pose_already_matches():
    c, _ = _ctrl()
    assert c.decide("sleep", wake=False, noise=False, present=DOWN) is None
    assert c.target == pytest.approx(DOWN)


def test_moves_on_mismatch_then_stops_once_reached():
    c, _ = _ctrl()
    want = c.decide("sleep", wake=True, noise=False, present=DOWN)
    assert want == pytest.approx(WAKE)
    c.note_result(want, ok=True, present=WAKE)
    assert c.decide("sleep", wake=True, noise=False, present=WAKE) is None


def test_listening_toggle_in_sleep_moves_immediately():
    c, _ = _ctrl()
    c.note_result(c.decide("sleep", wake=True, noise=False, present=DOWN),
                  ok=True, present=WAKE)
    # wake word disarmed while still asleep -> both down right away
    assert c.decide("sleep", wake=False, noise=False,
                    present=WAKE) == pytest.approx(DOWN)


def test_drift_is_corrected_with_backoff_not_hammered():
    c, clk = _ctrl()
    want = c.decide("statue", wake=True, noise=False, present=DOWN)
    c.note_result(want, ok=True, present=DOWN)     # did not reach (blocked)
    assert c.decide("statue", wake=True, noise=False, present=DOWN) is None
    clk.t += 10.0
    want = c.decide("statue", wake=True, noise=False, present=DOWN)
    assert want == pytest.approx(WAKE)
    c.note_result(want, ok=False, present=DOWN)
    clk.t += 20.0                                   # second backoff is 30 s
    assert c.decide("statue", wake=True, noise=False, present=DOWN) is None
    clk.t += 10.0
    assert c.decide("statue", wake=True, noise=False,
                    present=DOWN) == pytest.approx(WAKE)


def test_goto_sleep_fold_in_statue_is_re_raised():
    # e.g. a Statue rest that ran goto_sleep folded both antennas while the
    # wake word is still armed: the left antenna must come back up.
    c, _ = _ctrl()
    c.note_result(c.decide("statue", wake=True, noise=False, present=DOWN),
                  ok=True, present=WAKE)
    assert c.decide("statue_rest", wake=True, noise=False,
                    present=DOWN) == pytest.approx(WAKE)


def test_unreadable_pose_moves_once_per_target():
    c, _ = _ctrl()
    want = c.decide("sleep", wake=False, noise=True, present=None)
    assert want == pytest.approx([ai.RIGHT_UP, ai.LEFT_DOWN])
    c.note_result(want, ok=True, present=None)
    assert c.decide("sleep", wake=False, noise=True, present=None) is None
    assert c.decide("sleep", wake=False, noise=False,
                    present=None) == pytest.approx(DOWN)


def test_leaving_indicator_modes_resets():
    c, _ = _ctrl()
    c.note_result(c.decide("sleep", wake=True, noise=False, present=DOWN),
                  ok=True, present=WAKE)
    assert c.decide("active", wake=False, noise=False, present=UP) is None
    assert c.target is None
    # back to sleep: decides afresh
    assert c.decide("sleep", wake=True, noise=False,
                    present=DOWN) == pytest.approx(WAKE)


# ---- motor sequence ----------------------------------------------------------

class _Reachy:
    def __init__(self, *, raise_goto=False):
        self.calls: list[tuple] = []
        self.raise_goto = raise_goto

    def enable_motors(self, ids=None):
        self.calls.append(("enable", tuple(ids) if ids else None))

    def disable_motors(self, ids=None):
        self.calls.append(("disable", tuple(ids) if ids else None))

    def goto_target(self, *a, **k):
        self.calls.append(("goto", a, k))
        if self.raise_goto:
            raise RuntimeError("boom")


ANT = ("left_antenna", "right_antenna")


def test_apply_from_torque_off_energises_briefly_then_rests():
    # The daemon ignores antenna targets while its mode is ``disabled``, so a
    # target-only write would do nothing. Enable (pins every joint at its
    # present pose: the head does not move), ease the antennas, disable.
    r = _Reachy()
    assert ai.apply_pose(r, WAKE, motors_disabled=True, sleep=lambda s: None)
    assert r.calls[0] == ("enable", None)
    kind, args, kw = r.calls[1]
    assert kind == "goto" and args == ()
    assert kw["antennas"] == pytest.approx(WAKE)
    assert kw["body_yaw"] is None and "head" not in kw
    assert kw["duration"] > 0
    assert r.calls[2:] == [("disable", None), ("disable", ANT)]


def test_apply_with_motors_on_only_touches_antenna_torque():
    r = _Reachy()
    assert ai.apply_pose(r, DOWN, motors_disabled=False, sleep=lambda s: None)
    assert r.calls[0] == ("enable", ANT)
    assert r.calls[1][0] == "goto"
    assert r.calls[2:] == [("disable", ANT)]
    assert ("disable", None) not in r.calls          # head stays powered


def test_apply_always_rests_even_if_goto_fails():
    r = _Reachy(raise_goto=True)
    assert ai.apply_pose(r, DOWN, motors_disabled=True,
                         sleep=lambda s: None) is False
    assert ("disable", None) in r.calls and ("disable", ANT) in r.calls


def test_apply_uses_ungated_goto_when_installed():
    r = _Reachy()
    seen = []
    r._antenna_ungated_goto_target = lambda **k: seen.append(k)
    ai.apply_pose(r, DOWN, motors_disabled=True, sleep=lambda s: None)
    assert seen and seen[0]["antennas"] == pytest.approx(DOWN)


def test_apply_without_handle_is_a_noop():
    assert ai.apply_pose(None, DOWN, motors_disabled=True) is False


def test_classify_rejects_nonfinite_sensor_values():
    assert ai.classify([float("nan"), 0.17]) is None
    assert ai.classify([-0.17, float("inf")]) is None
    assert ai.classify([float("-inf"), 3.05]) is None


def test_apply_pose_does_not_energise_when_goto_missing_or_target_nonfinite():
    calls = []

    class NoGotoReachy:
        def enable_motors(self, *args, **kwargs):
            calls.append(("enable", args, kwargs))

        def disable_motors(self, *args, **kwargs):
            calls.append(("disable", args, kwargs))

    assert ai.apply_pose(NoGotoReachy(), ai.AWAKE_POSE, motors_disabled=True) is False
    assert calls == []

    class GoodReachy(NoGotoReachy):
        def goto_target(self, **kwargs):
            calls.append(("goto", kwargs))

    assert ai.apply_pose(GoodReachy(), [float("nan"), 0.17], motors_disabled=True) is False
    assert ai.apply_pose(GoodReachy(), ai.AWAKE_POSE, motors_disabled=True, duration=-1.0) is False
    assert calls == []
