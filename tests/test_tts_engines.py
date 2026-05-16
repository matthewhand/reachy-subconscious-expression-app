"""Contract tests for M22 — TTS engine abstraction."""

from __future__ import annotations

from pathlib import Path

import pytest

from reachy_subconscious_expression_app.tts import engines as tts


def test_engines_registered():
    assert "espeak" in tts.ENGINES
    assert "piper" in tts.ENGINES
    assert "supertonic" in tts.ENGINES


def test_each_engine_reports_availability():
    for name, eng in tts.ENGINES.items():
        # is_available must return a bool without raising
        assert isinstance(eng.is_available(), bool)


def test_piper_lists_curated_voices():
    voices = tts.list_voices("piper")
    assert "en_US-lessac-low" in voices
    # both male + female options present
    assert any("ryan" in v for v in voices)
    assert any("amy" in v for v in voices)


def test_supertonic_lists_voices():
    assert tts.list_voices("supertonic") == ["M1", "M2", "F1", "F2"]


def test_espeak_no_voices():
    assert tts.list_voices("espeak") == []


def test_get_engine_default_is_piper_or_fallback():
    """Default engine resolves to something available."""
    name, eng = tts.get_engine()
    assert name in tts.ENGINES
    assert eng.is_available()


def test_get_engine_respects_env(monkeypatch, tmp_path):
    monkeypatch.delenv("REACHY_TTS_ENGINE", raising=False)
    monkeypatch.setenv("REACHY_TTS_ENGINE", "espeak")
    # Also redirect the config file so a real /tmp/reachy-tts-engine.txt from a
    # live WebUI selection (M22.5 demo) doesn't shadow the env.
    monkeypatch.setattr(tts, "ENGINE_CONFIG_FILE", tmp_path / "no-such.txt")
    name, _ = tts.get_engine()
    # espeak is always available
    assert name == "espeak"


def test_get_engine_respects_override():
    name, _ = tts.get_engine(engine_override="espeak")
    assert name == "espeak"


def test_set_selection_writes_file(tmp_path, monkeypatch):
    cfg = tmp_path / "engine.txt"
    monkeypatch.setattr(tts, "ENGINE_CONFIG_FILE", cfg)
    tts.set_selection("supertonic")
    assert cfg.read_text().strip() == "supertonic"


def test_current_selection_payload_shape():
    s = tts.current_selection()
    assert "engine_id" in s
    assert "voice" in s
    assert "available_engines" in s
    assert "voices_by_engine" in s
    assert {e["id"] for e in s["available_engines"]} == {"piper", "supertonic", "espeak"}


def test_espeak_synthesize_smoke(tmp_path, monkeypatch):
    """espeak synth should produce a real wav file."""
    if not tts.EspeakEngine().is_available():
        pytest.skip("espeak not installed")
    monkeypatch.setattr(tts, "_out_dir", lambda: tmp_path)
    eng = tts.EspeakEngine()
    out = eng.synthesize_to_wav("hello tests")
    assert out is not None
    assert out.exists()
    assert out.stat().st_size > 0


def test_unknown_engine_falls_back_to_default():
    name, eng = tts.get_engine(engine_override="not-a-real-engine")
    # Should fall back via the default chain (piper → ... → espeak)
    assert name in tts.ENGINES
    assert eng.is_available()
