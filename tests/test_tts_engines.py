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
    assert {e["id"] for e in s["available_engines"]} == {"piper", "supertonic", "espeak", "network"}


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


# ---- M28 network TTS engine -----------------------------------------------


def test_network_engine_unavailable_without_env(monkeypatch):
    from reachy_subconscious_expression_app.tts.engines import NetworkTTSEngine
    monkeypatch.delenv("REACHY_TTS_NETWORK_URL", raising=False)
    monkeypatch.delenv("REACHY_TTS_NETWORK_KEY", raising=False)
    assert NetworkTTSEngine().is_available() is False


def test_network_engine_unavailable_with_url_only(monkeypatch):
    from reachy_subconscious_expression_app.tts.engines import NetworkTTSEngine
    monkeypatch.setenv("REACHY_TTS_NETWORK_URL", "https://example.com/v1")
    monkeypatch.delenv("REACHY_TTS_NETWORK_KEY", raising=False)
    assert NetworkTTSEngine().is_available() is False


def test_network_engine_available_when_both_env_set(monkeypatch):
    from reachy_subconscious_expression_app.tts.engines import NetworkTTSEngine
    monkeypatch.setenv("REACHY_TTS_NETWORK_URL", "https://example.com/v1")
    monkeypatch.setenv("REACHY_TTS_NETWORK_KEY", "fake-key")
    assert NetworkTTSEngine().is_available() is True


def test_network_engine_returns_none_on_http_error(monkeypatch, tmp_path):
    from reachy_subconscious_expression_app.tts.engines import NetworkTTSEngine
    import reachy_subconscious_expression_app.tts.engines as eng_mod
    monkeypatch.setenv("REACHY_TTS_NETWORK_URL", "https://example.com/v1")
    monkeypatch.setenv("REACHY_TTS_NETWORK_KEY", "fake-key")
    monkeypatch.setattr(eng_mod, "_out_dir", lambda: tmp_path)

    class _FakeResp:
        content = b""
        def raise_for_status(self):
            raise RuntimeError("simulated 500")

    def fake_post(*a, **kw):
        return _FakeResp()
    import httpx
    monkeypatch.setattr(httpx, "post", fake_post)

    assert NetworkTTSEngine().synthesize_to_wav("hello") is None


def test_network_engine_writes_wav_on_success(monkeypatch, tmp_path):
    from reachy_subconscious_expression_app.tts.engines import NetworkTTSEngine
    import reachy_subconscious_expression_app.tts.engines as eng_mod
    monkeypatch.setenv("REACHY_TTS_NETWORK_URL", "https://example.com/v1")
    monkeypatch.setenv("REACHY_TTS_NETWORK_KEY", "fake-key")
    monkeypatch.setenv("REACHY_TTS_NETWORK_MODEL", "tts-1-hd")
    monkeypatch.setenv("REACHY_TTS_NETWORK_VOICE", "echo")
    monkeypatch.setattr(eng_mod, "_out_dir", lambda: tmp_path)

    captured = {}
    class _OK:
        content = b"RIFFFAKEWAVDATA"
        def raise_for_status(self): pass
    def fake_post(url, headers=None, json=None, timeout=None):
        captured["url"] = url
        captured["headers"] = headers
        captured["json"] = json
        return _OK()
    import httpx
    monkeypatch.setattr(httpx, "post", fake_post)

    out = NetworkTTSEngine().synthesize_to_wav("hello world")
    assert out is not None
    assert out.exists()
    assert out.read_bytes() == b"RIFFFAKEWAVDATA"
    # Confirms we wire env + payload correctly
    assert captured["json"]["model"] == "tts-1-hd"
    assert captured["json"]["voice"] == "echo"
    assert captured["json"]["input"] == "hello world"
    assert captured["json"]["response_format"] == "wav"
    assert captured["headers"]["Authorization"] == "Bearer fake-key"
    assert captured["url"].endswith("/audio/speech")


def test_network_engine_includes_instructions_when_set(monkeypatch, tmp_path):
    from reachy_subconscious_expression_app.tts.engines import NetworkTTSEngine
    import reachy_subconscious_expression_app.tts.engines as eng_mod
    monkeypatch.setenv("REACHY_TTS_NETWORK_URL", "https://example.com/v1")
    monkeypatch.setenv("REACHY_TTS_NETWORK_KEY", "fake-key")
    monkeypatch.setenv("REACHY_TTS_NETWORK_INSTRUCTIONS", "speak warmly, slightly amused")
    monkeypatch.setattr(eng_mod, "_out_dir", lambda: tmp_path)

    captured = {}
    class _OK:
        content = b"WAV"
        def raise_for_status(self): pass
    import httpx
    monkeypatch.setattr(httpx, "post", lambda u, **kw: (captured.update(kw), _OK())[1])

    NetworkTTSEngine().synthesize_to_wav("hello")
    assert captured["json"]["instructions"] == "speak warmly, slightly amused"


def test_get_engine_picks_network_when_selected_and_available(monkeypatch):
    """Failover chain: if 'network' is the user's choice AND env is set,
    we get network. If env is missing, we fall through to piper/espeak."""
    from reachy_subconscious_expression_app.tts.engines import get_engine
    monkeypatch.setenv("REACHY_TTS_NETWORK_URL", "https://example.com/v1")
    monkeypatch.setenv("REACHY_TTS_NETWORK_KEY", "fake")
    eid, _eng = get_engine("network")
    assert eid == "network"


def test_get_engine_falls_through_when_network_unavailable(monkeypatch):
    from reachy_subconscious_expression_app.tts.engines import get_engine
    monkeypatch.delenv("REACHY_TTS_NETWORK_URL", raising=False)
    monkeypatch.delenv("REACHY_TTS_NETWORK_KEY", raising=False)
    # Asking for network when env is missing should land somewhere else
    eid, _eng = get_engine("network")
    assert eid != "network"
    assert eid in {"piper", "supertonic", "espeak"}


def test_network_engine_in_registry():
    from reachy_subconscious_expression_app.tts.engines import ENGINES
    assert "network" in ENGINES


# ---- M22 cascade: piper → supertonic → espeak ------------------------------


def _isolate_selection(monkeypatch, tmp_path):
    """Strip env + WebUI file selections so get_engine() walks pure defaults."""
    for var in (
        "REACHY_TTS_ENGINE",
        "REACHY_TTS_NETWORK_URL",
        "REACHY_TTS_NETWORK_KEY",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(tts, "ENGINE_CONFIG_FILE", tmp_path / "no-such.txt")


def test_get_engine_falls_back_to_supertonic_when_piper_unavailable(
    monkeypatch, tmp_path
):
    """If piper.is_available()=False but supertonic.is_available()=True,
    the default cascade must pick supertonic (not skip straight to espeak)."""
    _isolate_selection(monkeypatch, tmp_path)
    monkeypatch.setattr(tts.ENGINES["piper"], "is_available", lambda: False)
    monkeypatch.setattr(tts.ENGINES["supertonic"], "is_available", lambda: True)
    name, eng = tts.get_engine()
    assert name == "supertonic", (
        f"expected supertonic fallback after piper, got {name!r}"
    )


def test_get_engine_falls_back_to_espeak_when_piper_and_supertonic_unavailable(
    monkeypatch, tmp_path
):
    """When both neural engines are unavailable, espeak is the final fallback."""
    _isolate_selection(monkeypatch, tmp_path)
    monkeypatch.setattr(tts.ENGINES["piper"], "is_available", lambda: False)
    monkeypatch.setattr(tts.ENGINES["supertonic"], "is_available", lambda: False)
    name, _eng = tts.get_engine()
    assert name == "espeak"
