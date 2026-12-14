"""Guardian wiring for wave-to-chat (issue #48): a wave seen while IDLE plays
the wave-back greeting desire and enters chat (conscious.start()); the toggle,
Guard, Sleep and an in-progress chat all suppress it. Fake camera + fake pose
estimator: no torch, no motors."""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.behaviours import wave_to_chat
from reachy_subconscious_expression_app.core.queue import DesiresQueue
from reachy_subconscious_expression_app.guardian.orchestrator import (
    ConsciousHook,
    Guardian,
)
from reachy_subconscious_expression_app.subconscious.state_machine import (
    State,
    StateMachine,
)
from tests.unit.behaviours.wave_synth import static_raised_sequence, wave_sequence


class _Hook(ConsciousHook):
    def __init__(self):
        self.events: list[str] = []
        self._active = False

    def start(self):
        self.events.append("start")
        self._active = True

    def stop(self):
        self.events.append("stop")
        self._active = False

    def is_active(self):
        return self._active


class _Media:
    def get_frame(self):
        return object()  # opaque frame; the fake estimator ignores it


class _Reachy:
    media = _Media()


class _ScriptedPose:
    """Returns the next scripted keypoint set per call."""

    def __init__(self, seq):
        self._kps = [k for _t, k in seq]
        self.calls = 0

    def primary_keypoints(self, frame):
        k = self._kps[self.calls] if self.calls < len(self._kps) else None
        self.calls += 1
        return k


@pytest.fixture
def make(tmp_path, monkeypatch):
    from reachy_subconscious_expression_app.behaviours import listening
    monkeypatch.setattr(listening, "suspend_for_conversation", lambda: None)
    monkeypatch.setattr(listening, "restore_after_conversation", lambda: None)

    def _make(state=State.IDLE, seq=None):
        hook = _Hook()
        g = Guardian(state=StateMachine(initial=state),
                     queue=DesiresQueue(path=tmp_path / "desires.jsonl"),
                     conscious=hook, reachy=_Reachy())
        g._restore_volume_on_wake = lambda **_k: None
        g.touch_activity = lambda: None
        seq = seq if seq is not None else wave_sequence(fps=4.0, seconds=4.0)
        g._wave_pose = _ScriptedPose(seq)
        return g, hook, seq

    return _make


def _drive(g, seq):
    return [g._wave_tick(now=t) for t, _k in seq]


def test_wave_while_idle_greets_and_enters_chat(make):
    g, hook, seq = make()
    out = _drive(g, seq)
    assert out.count("triggered") == 1
    assert hook.events == ["start"]                       # chat mode entered
    drained = g.queue.drain()
    greets = [d for d in drained if d.intent == "greet"]
    assert len(greets) == 1                               # wave-back animation
    assert greets[0].primitives == ["enthusiastic1", "welcoming1"]
    assert greets[0].intensity == 1.0                     # big + visible
    assert greets[0].announce_text                        # spoken greeting


def test_chat_entry_forces_volume_100_and_restores_after(make):
    """Every chat entry sets the speaker to 100%; chat end restores the
    pre-chat level (e.g. night dim)."""
    g, hook, seq = make()

    class _Vol:
        def __init__(self): self.pct, self.sets = 30, []
        def current_percent(self): return self.pct
        def restore_full(self):
            self.pct = 100
            self.sets.append(100)
            return True

        def set_percent(self, p):
            self.pct = p
            self.sets.append(p)
            return True

    g._volume = _Vol()
    g._start_conversation(reason="wakeword")
    assert g._volume.pct == 100
    g._start_conversation(reason="again")                 # idempotent save
    g._stop_conversation(reason="hang-up")
    assert g._volume.pct == 30 and g._pre_chat_volume is None


def test_wave_forces_volume_up(make):
    """Like a wake-word chat summon: the speaker comes back even when the
    SFX mute-all latch holds it at 0%."""
    g, hook, seq = make()
    calls = []
    g._restore_volume_on_wake = lambda **k: calls.append(k)
    _drive(g, seq)
    assert calls == [{"force": True}]


def test_wave_asks_chat_agent_to_say_hello(make):
    """Announce TTS is gated off by default, so the spoken hello comes from
    the chat agent: a user-role conv-inject line once the session is live."""
    import json
    import time

    from reachy_subconscious_expression_app.agents import completion_handler as ch
    g, hook, seq = make()
    ch.CONV_ALIVE_FILE.parent.mkdir(parents=True, exist_ok=True)
    ch.CONV_ALIVE_FILE.touch()                            # session live
    _drive(g, seq)
    lines = [json.loads(x) for x in ch.CONV_INJECT_FILE.read_text().splitlines()]
    assert len(lines) == 1 and lines[0]["role"] == "user"
    assert "waved" in lines[0]["content"]
    assert lines[0]["ts"] <= time.time()


def test_wave_hello_waits_for_live_session(make):
    from reachy_subconscious_expression_app.agents import completion_handler as ch
    g, hook, seq = make()
    hook._active = True
    assert g._wave_spoken_hello(started_at=0.0, timeout_s=0.0) is False
    assert not ch.CONV_INJECT_FILE.exists()               # nothing injected
    hook._active = False                                  # chat gone -> skip
    ch.CONV_ALIVE_FILE.parent.mkdir(parents=True, exist_ok=True)
    ch.CONV_ALIVE_FILE.touch()
    assert g._wave_spoken_hello(started_at=0.0, timeout_s=0.0) is False


def test_static_raised_hand_does_nothing(make):
    g, hook, seq = make(seq=static_raised_sequence(seconds=6.0))
    _drive(g, seq)
    assert hook.events == [] and g.queue.drain() == []


def test_toggle_off_suppresses(make):
    wave_to_chat.set_config(enabled=False)
    g, hook, seq = make()
    out = _drive(g, seq)
    assert set(out) == {"disabled"}
    assert hook.events == [] and g._wave_pose.calls == 0  # no camera/pose work


def test_guard_mode_suppresses(make):
    g, hook, seq = make()
    g._guard_mode_active = True
    assert set(_drive(g, seq)) == {"ineligible"}
    assert hook.events == [] and g._wave_pose.calls == 0


def test_sleeping_suppresses(make):
    g, hook, seq = make(state=State.SLEEPING)
    assert set(_drive(g, seq)) == {"ineligible"}
    assert hook.events == []


def test_already_chatting_suppresses(make):
    g, hook, seq = make()
    hook._active = True
    assert set(_drive(g, seq)) == {"ineligible"}
    assert hook.events == []


def test_no_camera_is_ineligible(make):
    g, hook, seq = make()
    g._reachy = None
    assert set(_drive(g, seq)) == {"ineligible"}


def test_cooldown_setting_blocks_second_wave(make):
    wave_to_chat.set_config(cooldown_s=60)
    g, hook, seq = make(seq=wave_sequence(fps=4.0, seconds=4.0)
                        + wave_sequence(fps=4.0, seconds=4.0, t0=10.0))
    # end the first chat so the robot is idle again for the second wave
    out1 = _drive(g, seq[:16])
    hook._active = False
    g._wave.last_busy_ts = None  # isolate: test the trigger-anchored cooldown
    out2 = _drive(g, seq[16:])
    assert "triggered" in out1 and "cooldown" in out2
    assert hook.events == ["start"]


def test_min_waves_setting_applied_live(make):
    wave_to_chat.set_config(min_waves=5)
    g, hook, seq = make(seq=wave_sequence(fps=4.0, seconds=2.0))
    _drive(g, seq)
    assert g._wave.detector.params.min_reversals == 5
    assert hook.events == []
