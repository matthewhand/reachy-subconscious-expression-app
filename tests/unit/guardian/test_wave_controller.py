"""WaveToChatController — toggle, eligibility, cooldown, action order (#48)."""

from __future__ import annotations

from reachy_subconscious_expression_app.guardian.wave_controller import (
    COOLDOWN,
    DISABLED,
    INELIGIBLE,
    TRIGGERED,
    WATCH,
    WaveActions,
    WaveToChatController,
)
from tests.unit.behaviours.wave_synth import static_raised_sequence, wave_sequence


class _Rec:
    def __init__(self):
        self.calls: list[str] = []

    def actions(self):
        return WaveActions(greet=lambda: self.calls.append("greet"),
                           start_chat=lambda: self.calls.append("chat"))


def _run(ctl, seq, rec, *, enabled=True, eligible=True, cooldown_s=30.0):
    return [ctl.on_pose(k, t, enabled=enabled, eligible=eligible,
                        cooldown_s=cooldown_s, actions=rec.actions())
            for t, k in seq]


def test_wave_fires_greeting_then_chat():
    ctl, rec = WaveToChatController(), _Rec()
    out = _run(ctl, wave_sequence(fps=4.0, seconds=4.0), rec)
    assert out.count(TRIGGERED) == 1  # 2nd in-sequence wave hits the cooldown
    assert COOLDOWN in out
    assert rec.calls == ["greet", "chat"]
    assert ctl.triggers == 1


def test_static_hand_never_fires():
    ctl, rec = WaveToChatController(), _Rec()
    out = _run(ctl, static_raised_sequence(seconds=6.0), rec)
    assert set(out) == {WATCH} and rec.calls == []


def test_toggle_off_suppresses():
    ctl, rec = WaveToChatController(), _Rec()
    out = _run(ctl, wave_sequence(fps=4.0, seconds=4.0), rec, enabled=False)
    assert set(out) == {DISABLED} and rec.calls == []


def test_ineligible_suppresses():
    ctl, rec = WaveToChatController(), _Rec()
    out = _run(ctl, wave_sequence(fps=4.0, seconds=4.0), rec, eligible=False)
    assert set(out) == {INELIGIBLE} and rec.calls == []


def test_cooldown_blocks_retrigger_then_expires():
    ctl, rec = WaveToChatController(), _Rec()
    _run(ctl, wave_sequence(fps=4.0, seconds=4.0, t0=0.0), rec, cooldown_s=30.0)
    second = _run(ctl, wave_sequence(fps=4.0, seconds=4.0, t0=10.0), rec, cooldown_s=30.0)
    assert COOLDOWN in second and TRIGGERED not in second
    third = _run(ctl, wave_sequence(fps=4.0, seconds=4.0, t0=60.0), rec, cooldown_s=30.0)
    assert TRIGGERED in third
    assert rec.calls == ["greet", "chat", "greet", "chat"]


def test_goodbye_wave_right_after_chat_ends_is_blocked():
    """Cooldown is also anchored on the last busy (ineligible) tick."""
    ctl, rec = WaveToChatController(), _Rec()
    # chatting for a long time (ineligible), ends at t=500
    for t in range(0, 501, 50):
        ctl.on_pose(None, float(t), enabled=True, eligible=False,
                    cooldown_s=30.0, actions=rec.actions())
    out = _run(ctl, wave_sequence(fps=4.0, seconds=4.0, t0=505.0), rec)
    assert COOLDOWN in out and rec.calls == []
    out = _run(ctl, wave_sequence(fps=4.0, seconds=4.0, t0=540.0), rec)
    assert TRIGGERED in out and rec.calls == ["greet", "chat"]


def test_zero_cooldown_allows_immediate_retrigger():
    ctl, rec = WaveToChatController(), _Rec()
    first = _run(ctl, wave_sequence(fps=4.0, seconds=2.0), rec, cooldown_s=0.0)
    second = _run(ctl, wave_sequence(fps=4.0, seconds=2.0, t0=3.0), rec, cooldown_s=0.0)
    assert TRIGGERED in first and TRIGGERED in second and COOLDOWN not in second


def test_greet_failure_still_starts_chat():
    ctl = WaveToChatController()
    calls = []

    def boom():
        raise RuntimeError("motor queue down")

    acts = WaveActions(greet=boom, start_chat=lambda: calls.append("chat"))
    for t, k in wave_sequence(fps=4.0, seconds=4.0):
        ctl.on_pose(k, t, enabled=True, eligible=True, cooldown_s=30, actions=acts)
    assert calls == ["chat"]


def test_set_min_waves_updates_detector():
    ctl = WaveToChatController()
    ctl.set_min_waves(4)
    assert ctl.detector.params.min_reversals == 4
