"""Issue #85 — ignore hey_mycroft unless the OpenAI realtime budget
guard is currently armed.

The rule is a small per-wake-word table (``requires_armed_realtime``), not
a special case scattered through the listener / guardian. These tests never
authorise or open an OpenAI session.
"""

from __future__ import annotations

import logging

import pytest

from reachy_subconscious_expression_app.conversation import realtime_guard as rg
from reachy_subconscious_expression_app.core.queue import DesiresQueue
from reachy_subconscious_expression_app.guardian.orchestrator import (
    ConsciousHook,
    Guardian,
)
from reachy_subconscious_expression_app.subconscious.state_machine import (
    State,
    StateMachine,
)
from reachy_subconscious_expression_app.wakewords import gating
from reachy_subconscious_expression_app.wakewords import mode_map
from reachy_subconscious_expression_app.wakewords.listener import WakeWordListener


# Words the REQ lists as unchanged (plus the default chat word).
_UNAFFECTED = (
    "okay_nabu",
    "okay_computer",
    "hey_home_assistant",
    "choo_choo_homie",
    "alexa",
)


class RecordingHook(ConsciousHook):
    def __init__(self) -> None:
        self.events: list[str] = []

    def start(self) -> None:
        self.events.append("start")

    def stop(self) -> None:
        self.events.append("stop")


@pytest.fixture
def isolated_rt(tmp_path, monkeypatch):
    """Redirect the arm/ledger files; never touch a live OpenAI session."""
    monkeypatch.setenv("REACHY_RT_LEDGER_FILE", str(tmp_path / "budget.json"))
    monkeypatch.setenv("REACHY_RT_ARM_FILE", str(tmp_path / "arm.json"))
    monkeypatch.delenv("REACHY_RT_ENABLED", raising=False)
    monkeypatch.delenv("REACHY_OPENAI_REALTIME_KEY", raising=False)
    rg._reset_for_tests()
    yield tmp_path
    rg._reset_for_tests()


@pytest.fixture
def guardian(tmp_path, monkeypatch, isolated_rt):
    monkeypatch.delenv("REACHY_WAKE_MODELS", raising=False)
    g = Guardian(
        state=StateMachine(initial=State.IDLE),
        queue=DesiresQueue(path=tmp_path / "q.jsonl"),
        conscious=RecordingHook(),
    )
    g._spawn_subconscious = lambda: None
    g._stop_subconscious = lambda: None
    g._restore_volume_on_wake = lambda **_k: None
    return g


# ---- table: data-driven flag ----------------------------------------------

def test_only_hey_mycroft_requires_armed_realtime():
    assert gating.gate_for("hey_mycroft").requires_armed_realtime is True
    assert gating.gate_for("Hey Mycroft").requires_armed_realtime is True
    assert gating.gate_for("hey-mycroft").requires_armed_realtime is True
    for name in _UNAFFECTED:
        gate = gating.gate_for(name)
        assert gate.requires_armed_realtime is False, name


def test_accept_wake_uses_injected_armed_flag():
    """Callers (and tests) can pass ``armed=`` so they never open a session."""
    assert gating.accept_wake("hey_mycroft", armed=False) is False
    assert gating.accept_wake("hey_mycroft", armed=True) is True
    assert gating.accept_wake("Hey Mycroft", armed=False) is False
    for name in _UNAFFECTED:
        assert gating.accept_wake(name, armed=False) is True, name
        assert gating.accept_wake(name, armed=True) is True, name


def test_accept_wake_reads_arm_status_not_enabled(isolated_rt, monkeypatch):
    """The gate keys off the one-shot arm file, not REACHY_RT_ENABLED.

    Disabled-but-armed is how today's idle-mapped mycroft still fires
    (``test_armed_but_disabled_mycroft_stays_idle``); this must stay.
    """
    assert gating.accept_wake("hey_mycroft") is False
    rg.arm(source="test")
    assert gating.accept_wake("hey_mycroft") is True
    monkeypatch.setenv("REACHY_RT_ENABLED", "1")
    assert gating.accept_wake("hey_mycroft") is True
    rg.disarm()
    assert gating.accept_wake("hey_mycroft") is False


def test_accept_wake_fails_closed_when_arm_status_raises(monkeypatch):
    monkeypatch.setattr(
        rg, "arm_status", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    assert gating.accept_wake("hey_mycroft") is False
    assert gating.accept_wake("okay_nabu") is True


# ---- guardian: ignored when unarmed ---------------------------------------

def test_unarmed_hey_mycroft_is_logged_and_does_nothing(guardian, caplog, monkeypatch):
    g = guardian
    mode_map.set_mode("hey_mycroft", "idle")
    side: list[str] = []
    g.wake = lambda **k: side.append("wake")
    g._play_idle_animation = lambda: side.append("anim")
    g._start_conversation = lambda **k: side.append("chat")
    g._enqueue_wake_ack_flick = lambda: side.append("flick")
    g._clear_sleep_sensitivity = lambda: side.append("sens")
    g._idle.reset = lambda: side.append("idle-reset")
    ledger: list[dict] = []
    from reachy_subconscious_expression_app.core import live_contracts
    monkeypatch.setattr(
        live_contracts, "append_wake_event",
        lambda **k: ledger.append(k) or True,
    )

    with caplog.at_level(logging.INFO):
        g._on_wake_event("hey_mycroft", 1.00)

    assert g.state.current == State.IDLE
    assert side == []
    assert ledger == []
    assert g.conscious.events == []
    text = caplog.text.lower()
    assert "ignored" in text and "hey_mycroft" in text


def test_unarmed_hey_mycroft_does_not_leave_statue(guardian):
    g = guardian
    g._wait_in_statue = True
    g._statue = True
    mode_map.set_mode("hey_mycroft", "idle")
    g._on_wake_event("hey_mycroft", 1.00)
    assert g._statue is True
    assert g.state.current == State.IDLE
    assert g.conscious.events == []


def test_unarmed_hey_mycroft_does_not_wake_from_sleep(guardian):
    g = guardian
    assert g.state.transition(State.SLEEPING, reason="test")
    mode_map.set_mode("hey_mycroft", "idle")
    g._on_wake_event("hey_mycroft", 1.00)
    assert g.state.current == State.SLEEPING
    assert g.conscious.events == []


def test_unarmed_hey_mycroft_chat_mapped_still_ignored(guardian):
    """Default mode is expressive_chat; that path must not start either."""
    g = guardian
    assert g.state.transition(State.SLEEPING, reason="test")
    assert mode_map.mode_for("hey_mycroft") == mode_map.MODE_EXPRESSIVE_CHAT
    g._on_wake_event("hey_mycroft", 1.00)
    assert g.state.current == State.SLEEPING
    assert g.conscious.events == []


# ---- guardian: honoured when armed ----------------------------------------

def test_armed_hey_mycroft_idle_path_unchanged_when_disabled(guardian):
    """Armed + RT disabled + idle map: today's idle wake still runs."""
    g = guardian
    assert g.state.transition(State.SLEEPING, reason="test")
    mode_map.set_mode("hey_mycroft", "idle")
    rg.arm(source="test")
    called: list[str] = []
    g._handle_idle_wake = lambda m, s: called.append(m)
    g._on_wake_event("hey_mycroft", 0.95)
    assert called == ["hey_mycroft"]


def test_armed_hey_mycroft_routes_to_chat_when_enabled(guardian, monkeypatch, tmp_path):
    monkeypatch.setenv("REACHY_RT_ENABLED", "1")
    pf = tmp_path / "pipes.json"
    pf.write_text('{"hey_mycroft": {"conversation": "openai"}}')
    monkeypatch.setenv("REACHY_WAKE_PIPELINE_FILE", str(pf))
    mode_map.set_mode("hey_mycroft", "idle")
    rg.arm(source="test")
    g = guardian
    assert g.state.transition(State.SLEEPING, reason="test")
    g._on_wake_event("hey_mycroft", 0.95)
    assert g.state.current == State.LISTENING
    assert "start" in g.conscious.events


# ---- guardian: other words unaffected -------------------------------------

@pytest.mark.parametrize("name", ["okay_nabu", "choo_choo_homie"])
def test_other_chat_words_still_wake_when_unarmed(guardian, name):
    g = guardian
    assert g.state.transition(State.SLEEPING, reason="test")
    g._on_wake_event(name, 0.95)
    assert g.state.current == State.LISTENING
    assert "start" in g.conscious.events


def test_okay_computer_help_word_still_dispatches_when_unarmed(guardian):
    g = guardian
    seen: list[str] = []
    g._handle_help_wake = lambda m: seen.append(m)
    g._on_wake_event("okay_computer", 0.95)
    assert seen == ["okay_computer"]
    assert g.state.current == State.IDLE


def test_alexa_guard_word_still_dispatches_when_unarmed(guardian):
    g = guardian
    seen: list[str] = []
    g._handle_guard_wake = lambda m: seen.append(m)
    g._on_wake_event("alexa", 0.95)
    assert seen == ["alexa"]
    assert g.state.current == State.IDLE


# ---- listener: score 1.00 false trigger must not fire or steal cooldown --

def test_listener_drops_unarmed_mycroft_and_lets_sibling_fire(
        monkeypatch, isolated_rt):
    """Oct 20 false-triggers were score 1.00 with no arm. The listener
    must not call on_detected, and must not consume the sibling cooldown."""
    from tests.unit.wakewords.test_wake_sensitivity_integration import (
        BASE_CUTOFF,
        _FakeMicroDetector,
        _run_loop_with_fake_audio,
    )
    fired: list[tuple[str, float]] = []
    listener = WakeWordListener(
        ["hey_mycroft", "okay_nabu"],
        on_detected=lambda name, score: fired.append((name, score)),
    )
    myc = _FakeMicroDetector(prob=0.99, probability_cutoff=BASE_CUTOFF)
    nabu = _FakeMicroDetector(prob=0.99, probability_cutoff=BASE_CUTOFF)
    _run_loop_with_fake_audio(
        listener, {"hey_mycroft": myc, "okay_nabu": nabu}, monkeypatch, n_frames=4,
    )
    assert all(name != "hey_mycroft" for name, _ in fired), fired
    assert any(name == "okay_nabu" for name, _ in fired), fired
