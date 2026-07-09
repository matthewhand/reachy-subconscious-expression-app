"""Master TTS gate — DEFAULT OFF (WIP), persistent, fail-closed."""

from __future__ import annotations

import pytest

import reachy_subconscious_expression_app.tts.gate as tts_gate
from reachy_subconscious_expression_app.tts import engines as tts


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    # Override the suite-wide "on" fixture: this module tests the real
    # DEFAULT OFF semantics, so point at a missing file (and clear any
    # sibling written by the unit-tts conftest).
    p = tmp_path / "tts-enabled-off"
    if p.exists():
        p.unlink()
    monkeypatch.setattr(tts_gate, "ENABLED_FILE", p)


def test_default_is_off():
    assert tts_gate.DEFAULT_ENABLED is False
    assert tts_gate.enabled() is False


def test_set_enabled_roundtrip():
    tts_gate.set_enabled(True)
    assert tts_gate.enabled() is True
    tts_gate.set_enabled(False)
    assert tts_gate.enabled() is False


def test_on_synonyms(tmp_path, monkeypatch):
    p = tmp_path / "tts-enabled"
    monkeypatch.setattr(tts_gate, "ENABLED_FILE", p)
    for raw in ("on", "1", "true", "YES"):
        p.write_text(raw)
        assert tts_gate.enabled() is True, raw


def test_off_synonyms_and_garbage(tmp_path, monkeypatch):
    p = tmp_path / "tts-enabled"
    monkeypatch.setattr(tts_gate, "ENABLED_FILE", p)
    for raw in ("off", "0", "false", "no", "", "maybe"):
        p.write_text(raw)
        assert tts_gate.enabled() is False, raw


def test_speak_suppressed_when_off(monkeypatch, tmp_path):
    """speak() must no-op when the master gate is off (default)."""
    monkeypatch.setattr(tts_gate, "ENABLED_FILE", tmp_path / "missing")
    called = {"n": 0}

    class FakeSink:
        def play_blocking(self, wav):
            called["n"] += 1
            return True

    monkeypatch.setattr("reachy_subconscious_expression_app.tts.audio_sink.get_sink",
                        lambda: FakeSink())
    assert tts.speak("hello") is False
    assert called["n"] == 0


def test_speak_runs_when_on(monkeypatch, tmp_path):
    monkeypatch.setattr(tts_gate, "ENABLED_FILE", tmp_path / "tts-enabled")
    tts_gate.set_enabled(True)
    called = {"n": 0}

    class FakeEng:
        engine_id = "espeak"
        def is_available(self):
            return True
        def synthesize_to_wav(self, text, voice=None, instructions=None):
            p = tmp_path / "out.wav"
            p.write_bytes(b"RIFF")
            return p

    class FakeSink:
        def play_blocking(self, wav):
            called["n"] += 1
            return True

    monkeypatch.setattr(tts, "get_engine", lambda engine=None: ("espeak", FakeEng()))
    monkeypatch.setattr("reachy_subconscious_expression_app.tts.audio_sink.get_sink",
                        lambda: FakeSink())
    assert tts.speak("hello") is True
    assert called["n"] == 1
