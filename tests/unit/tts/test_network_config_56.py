"""Issue #56 (C9): one TTS model normaliser + one speech URL builder."""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.tts.network_config import (
    DEFAULT_TTS_MODEL, normalize_tts_model, speech_url,
)


@pytest.mark.parametrize("raw", [None, "", "  ", "breeze", "breeze-tts",
                                 "breeze_tts", "breeze-stream", "Breeze-Stream",
                                 "breeze_stream"])
def test_breeze_aliases_map_to_breeze(raw):
    assert normalize_tts_model(raw) == "breeze" == DEFAULT_TTS_MODEL


def test_other_models_pass_through():
    assert normalize_tts_model("tts-1") == "tts-1"
    assert normalize_tts_model("gpt-4o-mini-tts") == "gpt-4o-mini-tts"


@pytest.mark.parametrize("base,want", [
    ("http://h:1", "http://h:1/v1/audio/speech"),
    ("http://h:1/", "http://h:1/v1/audio/speech"),
    ("http://h:1/v1", "http://h:1/v1/audio/speech"),
    ("http://h:1/v1/", "http://h:1/v1/audio/speech"),
    ("http://h:1/v1/audio/speech", "http://h:1/v1/audio/speech"),
    ("", ""), (None, ""),
])
def test_speech_url(base, want):
    assert speech_url(base) == want


def test_pipeline_and_engine_agree(monkeypatch):
    """The chat pipeline and the announcement engine build the same URL and
    model from the same env (the pipeline used to 404 on a /v1-less base,
    and on ``breeze-stream``)."""
    from reachy_subconscious_expression_app.conversation.local_pipeline import (
        LocalPipelineHandler,
    )
    from reachy_subconscious_expression_app.tts import engines

    monkeypatch.delenv("LOCAL_TTS_URL", raising=False)
    monkeypatch.delenv("LOCAL_TTS_MODEL", raising=False)
    monkeypatch.setenv("REACHY_TTS_NETWORK_URL", "http://tts.invalid:18080")
    monkeypatch.setenv("REACHY_TTS_NETWORK_MODEL", "breeze-stream")
    h = LocalPipelineHandler(deps=None)
    assert h._tts_url == "http://tts.invalid:18080/v1/audio/speech"
    assert h._tts_model == "breeze"

    posted = {}

    class _R:
        status_code = 200
        content = b"RIFF"

        def raise_for_status(self):
            raise RuntimeError("stop here")

    def _post(url, **kw):
        posted["url"] = url
        posted["model"] = kw["json"]["model"]
        return _R()

    import httpx
    monkeypatch.setattr(httpx, "post", _post)
    monkeypatch.setattr(engines, "resolve_network_env",
                        lambda k: {"REACHY_TTS_NETWORK_URL": "http://tts.invalid:18080",
                                   "REACHY_TTS_NETWORK_MODEL": "breeze-stream"}.get(k, ""))
    engines.NetworkTTSEngine().synthesize_to_wav("hello there 56")
    assert posted == {"url": "http://tts.invalid:18080/v1/audio/speech",
                      "model": "breeze"}


@pytest.mark.asyncio
async def test_change_voice_normalises_model():
    from reachy_subconscious_expression_app.conversation.local_pipeline import (
        LocalPipelineHandler,
    )
    h = LocalPipelineHandler(deps=None)
    await h.change_voice("breeze-stream")
    assert h._tts_model == "breeze"
    assert h.get_current_voice() == "breeze-stream"
