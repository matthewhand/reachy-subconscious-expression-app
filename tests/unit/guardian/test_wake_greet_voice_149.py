"""Issue #149 — wake greeting uses the pinned network voice, piper fallback."""

from __future__ import annotations

from reachy_subconscious_expression_app.guardian.orchestrator import (
    ConsciousHook,
    Guardian,
)
from reachy_subconscious_expression_app.core.queue import DesiresQueue
from reachy_subconscious_expression_app.identity.personas import current_persona
from reachy_subconscious_expression_app.subconscious.state_machine import (
    State,
    StateMachine,
)
from reachy_subconscious_expression_app.tts import engines as eng
from reachy_subconscious_expression_app.tts import network_config


class RecordingHook(ConsciousHook):
    def __init__(self) -> None:
        self.events: list[str] = []
        self._active = False

    def start(self) -> None:
        self.events.append("start")
        self._active = True

    def stop(self) -> None:
        self.events.append("stop")
        self._active = False

    def is_active(self) -> bool:
        return self._active


def _guardian(queue):
    g = Guardian(
        state=StateMachine(initial=State.IDLE),
        queue=queue,
        conscious=RecordingHook(),
    )
    g._spawn_subconscious = lambda: None
    return g


def test_greet_uses_network_engine_when_configured(tmp_path, monkeypatch):
    monkeypatch.setattr(eng, "network_configured", lambda: True)
    queue = DesiresQueue(path=tmp_path / "desires.jsonl")
    g = _guardian(queue)
    g._enqueue_greet_desire("test")
    greet = queue.drain()[-1]
    assert greet.intent == "greet"
    assert greet.announce_engine == "network"
    piper_id = current_persona().voice
    assert greet.announce_voice != piper_id
    if greet.announce_voice:
        assert not str(greet.announce_voice).startswith("en_")


def test_greet_keeps_persona_piper_voice_offline(tmp_path, monkeypatch):
    monkeypatch.setattr(eng, "network_configured", lambda: False)
    queue = DesiresQueue(path=tmp_path / "desires.jsonl")
    g = _guardian(queue)
    g._enqueue_greet_desire("test")
    greet = queue.drain()[-1]
    assert greet.announce_engine in (None, "piper")
    assert greet.announce_voice == current_persona().voice


def test_wake_cache_prebuild_uses_engine_cascade(tmp_path, monkeypatch):
    seen: list[str | None] = []

    class _Eng:
        def synthesize_to_wav(self, text, voice=None, instructions=None):
            return tmp_path / "no.wav"

    def fake_get_engine(override=None):
        seen.append(override)
        return ("network", _Eng())

    monkeypatch.setattr(eng, "network_configured", lambda: True)
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.tts.engines.get_engine",
        fake_get_engine,
    )
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.tts.wake_cache.prebuild_wake_cache",
        lambda *a, **k: None,
    )
    queue = DesiresQueue(path=tmp_path / "desires.jsonl")
    g = _guardian(queue)
    g._schedule_wake_ack_retry = lambda: None
    g._prebuild_wake_cache_worker()
    assert seen
    assert seen[0] in (None, "network")
    assert seen[0] != "piper"


def test_network_default_voice_is_not_piper():
    assert network_config.DEFAULT_TTS_VOICE
    assert not str(network_config.DEFAULT_TTS_VOICE).startswith("en_US-")
