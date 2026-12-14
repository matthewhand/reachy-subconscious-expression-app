"""Every TTS entry point must route spoken text through speech_text.

Announcement engines, speak(), conversation HTTP (SpeechTarget) and the
local-pipeline sentence path. Pipecat / cloud realtime synthesize remotely
and are covered by the voice-prompt line, not a local synth call.
"""

from __future__ import annotations

import inspect
from pathlib import Path

from reachy_subconscious_expression_app.conscious import conv_prompt
from reachy_subconscious_expression_app.core import processing_scope as ps
from reachy_subconscious_expression_app.tts import engines as eng
from reachy_subconscious_expression_app.tts import speech_text as st
from reachy_subconscious_expression_app.tts.speech_target import SpeechTarget

_REPO = Path(__file__).resolve().parents[3]
_CONV_DIR = _REPO / "reachy_subconscious_expression_app" / "conversation"
_LP = (
    (_CONV_DIR / "local_pipeline.py").read_text(encoding="utf-8")
    + "\n"
    + (_CONV_DIR / "llm_helpers.py").read_text(encoding="utf-8")
    + "\n"
    + (_CONV_DIR / "llm_streaming.py").read_text(encoding="utf-8")
    + "\n"
    + (_CONV_DIR / "tts_streaming.py").read_text(encoding="utf-8")
)


def _src(obj) -> str:
    return inspect.getsource(obj)


def test_every_engine_synthesize_calls_prepare():
    for cls in (
        eng.EspeakEngine,
        eng.PiperEngine,
        eng.SupertonicEngine,
        eng.NetworkTTSEngine,
    ):
        src = _src(cls.synthesize_to_wav)
        assert "prepare_speech_text" in src or "_prepare_tts_text" in src, (
            f"{cls.__name__}.synthesize_to_wav bypasses speech sanitizer"
        )


def test_speak_calls_prepare():
    src = _src(eng.speak)
    assert "prepare_speech_text" in src or "_prepare_tts_text" in src


def test_speech_target_payload_calls_prepare():
    src = _src(SpeechTarget.payload)
    assert "prepare_speech_text" in src or "sanitize_speech_text" in src
    assert "publish=False" in src or "publish = False" in src


def test_stream_tts_sentence_calls_sanitizer():
    assert "_prepare_speech_chunk" in _LP
    assert "normalize_tts_text" in _LP
    assert "SpeechTextSanitizer" in _LP


def test_normalize_tts_text_uses_sanitizer():
    assert "def normalize_tts_text" in _LP
    assert "prepare_speech_text" in _LP


def test_llm_stream_strips_markdown_before_history_and_chunker():
    """Layer 1: tokens are sanitised before assistant_tokens and chunker.feed."""
    consume = _LP.split("async def _consume_chat_sse")[1].split(
        "async def _run_llm_and_tts")[0]
    assert "stream_san" in consume
    assert "SpeechTextSanitizer" in consume or "_llm_stream_sanitizer" in consume
    assert "looks_like_json_blob" in consume
    assert consume.index("looks_like_json_blob") < consume.index("assistant_tokens.append")
    assert consume.index("stream_san.feed") < consume.index("assistant_tokens.append")
    assert consume.index("stream_san.feed") < consume.index("chunker.feed")


def test_tts_worker_does_not_reset_shared_sanitizer():
    worker = _LP.split("async def _tts_worker")[1].split(
        "def _default_speech_target")[0]
    assert "_reset_speech_sanitizer" not in worker
    assert "SpeechTextSanitizer" in worker


def test_consume_reuses_turn_stream_sanitizer():
    consume = _LP.split("async def _consume_chat_sse")[1].split(
        "async def _run_llm_and_tts")[0]
    assert "_llm_stream_sanitizer" in consume


def test_two_layers_llm_then_tts():
    """Belt and braces: stream strip plus TTS choke both present."""
    assert "stream_san.feed" in _LP
    assert "_prepare_speech_chunk" in _LP
    tts_src = _src(eng.speak) + _src(SpeechTarget.payload)
    assert "prepare_speech_text" in tts_src or "_prepare_tts_text" in tts_src


def test_motion_speak_wrapper_uses_engines_speak():
    mx = (
        _REPO / "reachy_subconscious_expression_app" / "subconscious"
        / "motion_executor.py"
    ).read_text(encoding="utf-8")
    fn = mx.split("def _speak(")[1].split("\ndef ")[0]
    assert "speak(" in fn


def test_pipecat_client_has_no_local_synth():
    from reachy_subconscious_expression_app.conversation import pipecat_client
    src = inspect.getsource(pipecat_client)
    assert "synthesize_to_wav" not in src
    assert "engines.speak" not in src


def test_pipecat_fallback_line_is_sanitized_before_local_tts():
    """pipecat_fast audio is remote; any local spoken fallback still hits the choke."""
    assert "_speak_voice_fallback_once" in _LP
    fn = _LP.split("async def _speak_voice_fallback_once")[1].split(
        "async def _queue_pipecat_playback")[0]
    assert "prepare_speech_text" in fn
    assert "_stream_tts_sentence" in fn


def test_payload_strips_markdown_from_input(monkeypatch):
    monkeypatch.delenv("REACHY_TTS_NETWORK_VOICE", raising=False)
    t = SpeechTarget(provider="audiocpp", url="u", model="breeze")
    body = t.payload("Say **hello** now.")
    assert body["input"] == "Say hello now."
    assert "*" not in body["input"]


def test_payload_does_not_clobber_emoji_side_channel():
    st.reset_stripped_emoji()
    result = st.sanitize_speech_text("Hi 👍 there")
    assert result.emoji == ("👍",)
    assert st.last_stripped_emoji() == ("👍",)
    t = SpeechTarget(provider="f5", url="u", voice="Emilia")
    body = t.payload(result.text)
    assert body["input"] == "Hi there"
    assert st.last_stripped_emoji() == ("👍",)


def test_f5_payload_strips_markdown():
    t = SpeechTarget(provider="f5", url="u", voice="Emilia")
    body = t.payload("See [docs](https://example.com) please.")
    assert body["input"] == "See docs please."
    assert "http" not in body["input"]


def test_speak_prepares_text_before_engine(monkeypatch):
    seen: list[str] = []

    class _Eng:
        engine_id = "espeak"

        def synthesize_to_wav(self, text, voice=None, instructions=None):
            seen.append(text)
            return None

    monkeypatch.setattr(eng, "get_engine", lambda _e=None: ("espeak", _Eng()))
    monkeypatch.setattr(eng, "resolve_announce_voice", lambda **k: None)
    monkeypatch.setattr("reachy_subconscious_expression_app.tts.gate.enabled",
                        lambda: True)
    # espeak fallback also sanitizes; stub it so we only see the first call
    monkeypatch.setattr(
        eng.EspeakEngine, "synthesize_to_wav",
        lambda self, text, voice=None, instructions=None: seen.append(text) or None,
    )
    assert eng.speak("Hello **world**") is False
    assert seen
    assert all("*" not in t for t in seen)
    assert any("Hello" in t and "world" in t for t in seen)


def test_device_prompt_asks_for_plain_speech():
    prompt = ps.device_system_prompt()
    low = prompt.lower()
    assert "markdown" in low or "plain" in low
    assert "spoken" in low
    assert ps.approx_tokens(prompt) < 150
    assert ps.device_system_prompt() == prompt


def test_voice_filter_asks_for_plain_speech():
    out = conv_prompt.filter_instructions("You are Reachy.")
    low = out.lower()
    assert "markdown" in low
    assert "plain" in low or "spoken" in low
    # Mode semantics stay LLM-driven — no keyword lists in the speech line.
    assert "go to sleep" not in low


def test_speech_style_line_is_short():
    line = st.SPEECH_STYLE_LINE
    assert len(line) < 120
    assert "markdown" in line.lower()
