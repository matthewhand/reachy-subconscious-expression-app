"""Phase 1: persona map + network prefer honesty."""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.tts import engines as eng
from reachy_subconscious_expression_app.tts import gate as tts_gate
from reachy_subconscious_expression_app.tts import voice_matrix as vm


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(eng, "ENGINE_CONFIG_FILE", tmp_path / "tts-engine.txt")
    monkeypatch.setattr(eng, "VOICE_CONFIG_FILE", tmp_path / "tts-voice.txt")
    monkeypatch.setattr(tts_gate, "ENABLED_FILE", tmp_path / "tts-enabled")
    monkeypatch.delenv("REACHY_TTS_ENGINE", raising=False)
    monkeypatch.delenv("REACHY_TTS_VOICE", raising=False)
    monkeypatch.setattr(eng, "network_configured", lambda: False)


def test_resolve_piper_uses_persona(monkeypatch):
    class P:
        voice = "en_US-amy-medium"
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.identity.personas.current_persona",
        lambda: P(),
    )
    assert eng.resolve_announce_voice(engine_id="piper") == "en_US-amy-medium"


def test_resolve_network_rejects_piper_persona_id(monkeypatch):
    monkeypatch.setattr(
        eng, "resolve_network_env", lambda name: "alloy",
    )
    v = eng.resolve_announce_voice(
        engine_id="network", explicit="en_US-lessac-low",
    )
    assert v == "alloy"


def test_get_engine_soft_prefers_network(monkeypatch):
    class Net:
        def is_available(self):
            return True
    monkeypatch.setattr(eng, "network_configured", lambda: True)
    # Ensure network engine reports available
    monkeypatch.setitem(eng.ENGINES, "network", type("N", (), {
        "engine_id": "network",
        "is_available": lambda self: True,
        "synthesize_to_wav": lambda *a, **k: None,
    })())
    eid, _ = eng.get_engine()
    assert eid == "network"


def test_get_engine_file_beats_network(monkeypatch, tmp_path):
    eng.ENGINE_CONFIG_FILE.write_text("espeak\n")
    monkeypatch.setattr(eng, "network_configured", lambda: True)
    monkeypatch.setitem(eng.ENGINES, "network", type("N", (), {
        "engine_id": "network",
        "is_available": lambda self: True,
        "synthesize_to_wav": lambda *a, **k: None,
    })())
    # espeak always available if which finds it; force available
    class Es:
        engine_id = "espeak"
        def is_available(self):
            return True
        def synthesize_to_wav(self, *a, **k):
            return None
    monkeypatch.setitem(eng.ENGINES, "espeak", Es())
    eid, _ = eng.get_engine()
    assert eid == "espeak"


def test_gate_still_default_off(tmp_path, monkeypatch):
    # Missing file → OFF (product default). Do not read live XDG state.
    monkeypatch.setattr(tts_gate, "ENABLED_FILE", tmp_path / "tts-enabled-missing")
    assert tts_gate.enabled() is False


def test_matrix_gate_off_and_no_chat_parity(tmp_path, monkeypatch):
    monkeypatch.setattr(tts_gate, "ENABLED_FILE", tmp_path / "tts-enabled")
    tts_gate.set_enabled(False)
    m = vm.build_voice_matrix()
    assert m["parity"] == "gate_off"
    assert m["phase"] == "2-persona-switch-voice-defaults"
    assert "honesty" in m
    note = m["conversation"]["note"].lower()
    assert "realtime" in note or "chat" in note
