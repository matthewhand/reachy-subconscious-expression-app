"""Unit tests for LocalPipelineHandler and local conversation pipeline."""

from __future__ import annotations

import asyncio
import io
import json
import wave
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import numpy as np
import pytest

pytest.importorskip("fastrtc")

from fastrtc import AdditionalOutputs

from reachy_subconscious_expression_app.conversation.local_pipeline import (
    LocalPipelineHandler,
    SentenceChunker,
)


def _make_dummy_wav_bytes(sample_rate: int = 24000, n_samples: int = 480) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        pcm = (np.sin(np.linspace(0, 1, n_samples)) * 5000).astype(np.int16)
        wf.writeframes(pcm.tobytes())
    return buf.getvalue()


class DummyDeps:
    def __init__(self) -> None:
        self.head_wobbler = MagicMock()
        self.head_wobbler.feed_pcm = MagicMock()
        self.head_wobbler.reset = MagicMock()
        self.head_wobbler.request_reset_after_current_audio = MagicMock()
        self.movement_manager = MagicMock()
        self.movement_manager.set_listening = MagicMock()
        self.movement_manager.set_speech_offsets = MagicMock()


# =========================================================================
# 1. SentenceChunker tests
# =========================================================================

def test_sentence_chunker_punctuation_split():
    chunker = SentenceChunker(min_chunk_len=2)
    tokens = ["Hello", ",", " Reachy", "!", " How", " are", " you", "?", " I", " am", " fine."]
    chunks = []
    for t in tokens:
        chunks.extend(chunker.feed(t))
    flush_res = chunker.flush()
    if flush_res:
        chunks.append(flush_res)

    assert chunks == ["Hello,", "Reachy!", "How are you?", "I am fine."]


def test_sentence_chunker_handles_decimals_and_numbers():
    chunker = SentenceChunker(min_chunk_len=2)
    tokens = ["Pi", " is", " 3.14", " approximately", ".", " And", " 1,000", " is", " a", " number", "!"]
    chunks = []
    for t in tokens:
        chunks.extend(chunker.feed(t))
    flush_res = chunker.flush()
    if flush_res:
        chunks.append(flush_res)

    assert "Pi is 3.14 approximately." in chunks
    assert "And 1,000 is a number!" in chunks


def test_sentence_chunker_buffer_overflow():
    chunker = SentenceChunker(min_chunk_len=2, max_buffer_chars=20)
    tokens = ["word1 ", "word2 ", "word3 ", "word4 ", "word5"]
    chunks = []
    for t in tokens:
        chunks.extend(chunker.feed(t))
    flush_res = chunker.flush()
    if flush_res:
        chunks.append(flush_res)

    assert len(chunks) >= 2
    assert "".join(chunks).replace(" ", "") == "word1word2word3word4word5"


# =========================================================================
# 2. LocalPipelineHandler lifecycle & config tests
# =========================================================================

@pytest.mark.asyncio
async def test_handler_lifecycle_and_voices():
    deps = DummyDeps()
    handler = LocalPipelineHandler(deps=deps, startup_voice="breeze-tts")

    assert handler.get_current_voice() == "breeze-tts"
    assert await handler.get_available_voices() == ["breeze-tts"]

    res = await handler.change_voice("custom-voice")
    assert "custom-voice" in res
    assert handler.get_current_voice() == "custom-voice"

    pers_res = await handler.apply_personality("test_profile")
    assert "test_profile" in pers_res

    # Reset profile to default
    await handler.apply_personality(None)

    copy_handler = handler.copy()
    assert copy_handler.get_current_voice() == "custom-voice"
    assert copy_handler.deps == deps

    await handler.start_up()
    assert handler._http_client is not None

    await handler.shutdown()
    assert handler._http_client is None
    deps.head_wobbler.reset.assert_called()


# =========================================================================
# 3. Audio input, VAD & Resampling
# =========================================================================

@pytest.mark.asyncio
async def test_handler_receive_and_resampling():
    deps = DummyDeps()
    handler = LocalPipelineHandler(deps=deps, vad_mode=2, silence_duration_s=0.1)

    # 12 speech frames (>= 10 min threshold) followed by 6 silence frames (>= 5 silence threshold)
    speech_sequence = [True] * 12 + [False] * 10
    step = 0

    def fake_detect(chunk_bytes):
        nonlocal step
        if step < len(speech_sequence):
            val = speech_sequence[step]
            step += 1
            return val
        return False

    handler._detect_speech = fake_detect
    handler._trigger_turn_processing = MagicMock()

    # Feed audio at 48000 Hz (each 960*3 samples = 3 frames of 640 bytes at 16kHz)
    dummy_48k = np.zeros(960 * 3, dtype=np.int16)
    for _ in range(10):
        await handler.receive((48000, dummy_48k))

    assert handler._trigger_turn_processing.called


# =========================================================================
# 4. STT primary and fallback
# =========================================================================

@pytest.mark.asyncio
async def test_stt_primary_success():
    deps = DummyDeps()
    handler = LocalPipelineHandler(
        deps=deps,
        stt_url="http://stt.example/v1/audio/transcriptions",
    )

    mock_client = MagicMock()
    mock_client.is_closed = False
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"text": "Hello robot"}

    async def fake_post(url, **kwargs):
        return mock_resp

    mock_client.post = fake_post
    handler._http_client = mock_client

    text = await handler._transcribe_audio(b"fake_wav")
    assert text == "Hello robot"


@pytest.mark.asyncio
async def test_stt_fallback_on_primary_failure():
    deps = DummyDeps()
    handler = LocalPipelineHandler(
        deps=deps,
        stt_url="http://stt.example/v1/audio/transcriptions",
        stt_fallback_url="http://stt-fallback.example/v1/audio/transcriptions",
    )

    mock_client = MagicMock()
    mock_client.is_closed = False

    primary_resp = MagicMock()
    primary_resp.status_code = 500
    primary_resp.text = "Internal Server Error"

    fallback_resp = MagicMock()
    fallback_resp.status_code = 200
    fallback_resp.json.return_value = {"text": "Fallback text"}

    calls = 0

    async def fake_post(url, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return primary_resp
        return fallback_resp

    mock_client.post = fake_post
    handler._http_client = mock_client

    text = await handler._transcribe_audio(b"fake_wav")
    assert text == "Fallback text"


# =========================================================================
# 5. Breeze TTS streaming & WAV Header Parsing
# =========================================================================

@pytest.mark.asyncio
async def test_breeze_tts_chunk_ingestion_and_wav_parsing():
    deps = DummyDeps()
    handler = LocalPipelineHandler(deps=deps)

    # 24kHz mono WAV with 480 samples
    wav_bytes = _make_dummy_wav_bytes(24000, 480)

    # Split into 5 small fragments to simulate network streaming
    frags = [
        wav_bytes[:15],
        wav_bytes[15:35],
        wav_bytes[35:55],
        wav_bytes[55:200],
        wav_bytes[200:],
    ]

    class FakeTTSStreamContext:
        def __init__(self, status_code=200):
            self.status_code = status_code
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def aiter_bytes(self):
            for f in frags:
                yield f

    mock_client = MagicMock()
    mock_client.stream.return_value = FakeTTSStreamContext()
    mock_client.is_closed = False
    handler._http_client = mock_client

    # Synthesize one sentence
    await handler._stream_tts_sentence("Testing Breeze TTS WAV parser.")

    # Check output queue
    queued_frames = []
    while not handler.output_queue.empty():
        item = await handler.output_queue.get()
        queued_frames.append(item)

    assert len(queued_frames) > 0
    sr, pcm = queued_frames[0]
    assert sr == 24000
    assert isinstance(pcm, np.ndarray)
    assert pcm.dtype == np.int16
    assert pcm.shape[0] == 1  # (1, N) layout
    deps.head_wobbler.feed_pcm.assert_called()


# =========================================================================
# 6. E2E Turn Processing (LLM + TTS + Output Queue)
# =========================================================================

@pytest.mark.asyncio
async def test_turn_processing_and_streaming_tts():
    deps = DummyDeps()
    handler = LocalPipelineHandler(deps=deps)

    wav_bytes = _make_dummy_wav_bytes(24000, 480)

    # Fake LLM streaming lines
    sse_lines = [
        "data: " + json.dumps({"choices": [{"delta": {"content": "Hello! "}}]}),
        "data: " + json.dumps({"choices": [{"delta": {"content": "I am "}}]}),
        "data: " + json.dumps({"choices": [{"delta": {"content": "Reachy."}}]}),
        "data: [DONE]",
    ]

    class FakeLLMStreamContext:
        def __init__(self, status_code=200):
            self.status_code = status_code
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def aiter_lines(self):
            for l in sse_lines:
                yield l

    class FakeTTSStreamContext:
        def __init__(self, status_code=200):
            self.status_code = status_code
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def aiter_bytes(self):
            # Stream in two chunks
            mid = len(wav_bytes) // 2
            yield wav_bytes[:mid]
            yield wav_bytes[mid:]

    mock_client = MagicMock()
    def mock_stream(method, url, **kwargs):
        if "chat/completions" in url:
            return FakeLLMStreamContext()
        else:
            return FakeTTSStreamContext()

    mock_client.stream.side_effect = mock_stream
    mock_client.is_closed = False
    handler._http_client = mock_client

    # Run LLM + TTS
    await handler._run_llm_and_tts("Hello robot!")

    # Check conversation history
    assert any(msg["role"] == "assistant" and "Hello! I am Reachy." in msg["content"] for msg in handler.conversation_history)

    # Verify audio chunks were put into output_queue
    queued_items = []
    while not handler.output_queue.empty():
        item = await handler.emit()
        queued_items.append(item)

    audio_frames = [item for item in queued_items if isinstance(item, tuple)]
    add_outputs = [item for item in queued_items if isinstance(item, AdditionalOutputs)]

    assert len(audio_frames) > 0
    assert len(add_outputs) > 0
    assert any(
        isinstance(getattr(o, "args", None), (tuple, list))
        and len(o.args) > 0
        and isinstance(o.args[0], dict)
        and o.args[0].get("role") == "assistant"
        for o in add_outputs
    )
    deps.head_wobbler.feed_pcm.assert_called()


# =========================================================================
# 7. Text injection via duck-typed connection
# =========================================================================

@pytest.mark.asyncio
async def test_conv_inject_compatibility():
    deps = DummyDeps()
    handler = LocalPipelineHandler(deps=deps)

    handler._run_llm_and_tts = AsyncMock()

    # Simulate conv_inject.py injecting a user message
    await handler.connection.conversation.item.create(
        item={
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "Injected user message"}],
        }
    )

    assert any(msg["role"] == "user" and msg["content"] == "Injected user message" for msg in handler.conversation_history)
    assert handler._run_llm_and_tts.called


# =========================================================================
# 8. Backend Selector tests
# =========================================================================

def test_backend_selector_local(monkeypatch):
    monkeypatch.setenv("CONVERSATION_BACKEND", "local")
    from reachy_subconscious_expression_app.conversation.backend_selector import (
        get_realtime_handler,
        get_handler_module_class,
    )
    deps = DummyDeps()
    handler = get_realtime_handler(deps)
    assert isinstance(handler, LocalPipelineHandler)

    module_name, class_name = get_handler_module_class()
    assert module_name == "reachy_subconscious_expression_app.conversation.local_pipeline"
    assert class_name == "LocalPipelineHandler"


def test_backend_selector_local_pipeline_alias(monkeypatch):
    monkeypatch.setenv("CONVERSATION_BACKEND", "local_pipeline")
    from reachy_subconscious_expression_app.conversation.backend_selector import (
        get_realtime_handler,
        get_handler_module_class,
    )
    deps = DummyDeps()
    handler = get_realtime_handler(deps)
    assert isinstance(handler, LocalPipelineHandler)

    module_name, class_name = get_handler_module_class()
    assert module_name == "reachy_subconscious_expression_app.conversation.local_pipeline"
    assert class_name == "LocalPipelineHandler"


def test_backend_selector_huggingface_fallback(monkeypatch):
    monkeypatch.setenv("CONVERSATION_BACKEND", "huggingface")
    from reachy_subconscious_expression_app.conversation.backend_selector import (
        get_realtime_handler,
        get_handler_module_class,
    )
    deps = DummyDeps()
    with patch("reachy_subconscious_expression_app.conversation.huggingface_realtime.HuggingFaceRealtimeHandler") as mock_hf:
        mock_instance = MagicMock()
        mock_hf.return_value = mock_instance
        handler = get_realtime_handler(deps)
        assert handler == mock_instance
        mock_hf.assert_called_once_with(deps, gradio_mode=False, instance_path=None)

    module_name, class_name = get_handler_module_class()
    assert module_name == "reachy_subconscious_expression_app.conversation.huggingface_realtime"
    assert class_name == "HuggingFaceRealtimeHandler"


def test_backend_selector_unset_defaults_to_huggingface(monkeypatch):
    monkeypatch.delenv("CONVERSATION_BACKEND", raising=False)
    from reachy_subconscious_expression_app.conversation.backend_selector import (
        get_realtime_handler,
        get_handler_module_class,
    )
    deps = DummyDeps()
    with patch("reachy_subconscious_expression_app.conversation.huggingface_realtime.HuggingFaceRealtimeHandler") as mock_hf:
        mock_instance = MagicMock()
        mock_hf.return_value = mock_instance
        handler = get_realtime_handler(deps)
        assert handler == mock_instance

    module_name, class_name = get_handler_module_class()
    assert module_name == "reachy_subconscious_expression_app.conversation.huggingface_realtime"
    assert class_name == "HuggingFaceRealtimeHandler"


def test_backend_selector_invalid_raises(monkeypatch):
    monkeypatch.setenv("CONVERSATION_BACKEND", "invalid_backend")
    from reachy_subconscious_expression_app.conversation.backend_selector import (
        get_realtime_handler,
        get_handler_module_class,
    )
    deps = DummyDeps()
    with pytest.raises(ValueError, match="unknown CONVERSATION_BACKEND='invalid_backend'"):
        get_realtime_handler(deps)

    with pytest.raises(ValueError, match="unknown CONVERSATION_BACKEND='invalid_backend'"):
        get_handler_module_class()


# =========================================================================
# 9. LLM Retry & Fallback tests
# =========================================================================

@pytest.mark.asyncio
async def test_llm_transient_failure_retries_and_succeeds(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    deps = DummyDeps()
    handler = LocalPipelineHandler(deps=deps)

    wav_bytes = _make_dummy_wav_bytes(24000, 480)
    call_count = 0

    class FakeFailingLLMStream:
        def __init__(self):
            self.status_code = 500
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def aread(self):
            return b"Internal Server Error"

    class FakeSuccessLLMStream:
        def __init__(self):
            self.status_code = 200
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def aiter_lines(self):
            yield "data: " + json.dumps({"choices": [{"delta": {"content": "Recovered from retry!"}}]})
            yield "data: [DONE]"

    class FakeTTSStream:
        def __init__(self):
            self.status_code = 200
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def aiter_bytes(self):
            yield wav_bytes

    def mock_stream(method, url, **kwargs):
        nonlocal call_count
        if "chat/completions" in url:
            call_count += 1
            if call_count == 1:
                return FakeFailingLLMStream()
            return FakeSuccessLLMStream()
        return FakeTTSStream()

    mock_client = MagicMock()
    mock_client.stream.side_effect = mock_stream
    mock_client.is_closed = False
    handler._http_client = mock_client

    await handler._run_llm_and_tts("Hello")
    assert call_count == 2
    assert any("Recovered from retry!" in msg["content"] for msg in handler.conversation_history)


@pytest.mark.asyncio
async def test_llm_fallback_model_used_on_failure(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    monkeypatch.setenv("LOCAL_LLM_FALLBACK_MODEL", "fallback-model")
    deps = DummyDeps()
    handler = LocalPipelineHandler(deps=deps)
    assert handler._llm_fallback_model == "fallback-model"

    models_called = []
    wav_bytes = _make_dummy_wav_bytes(24000, 480)

    class FakeFailingLLMStream:
        def __init__(self):
            self.status_code = 500
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def aread(self):
            return b"Primary model failure"

    class FakeFallbackLLMStream:
        def __init__(self):
            self.status_code = 200
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def aiter_lines(self):
            yield "data: " + json.dumps({"choices": [{"delta": {"content": "Answer from fallback!"}}]})
            yield "data: [DONE]"

    class FakeTTSStream:
        def __init__(self):
            self.status_code = 200
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def aiter_bytes(self):
            yield wav_bytes

    def mock_stream(method, url, **kwargs):
        if "chat/completions" in url:
            model = kwargs.get("json", {}).get("model")
            models_called.append(model)
            if model == "fallback-model":
                return FakeFallbackLLMStream()
            return FakeFailingLLMStream()
        return FakeTTSStream()

    mock_client = MagicMock()
    mock_client.stream.side_effect = mock_stream
    mock_client.is_closed = False
    handler._http_client = mock_client

    await handler._run_llm_and_tts("Hello")
    assert "fallback-model" in models_called
    assert any("Answer from fallback!" in msg["content"] for msg in handler.conversation_history)


@pytest.mark.asyncio
async def test_safe_run_llm_and_tts_handles_exceptions():
    deps = DummyDeps()
    handler = LocalPipelineHandler(deps=deps)

    async def fail_run(text):
        raise RuntimeError("Simulated network crash")

    handler._run_llm_and_tts = fail_run

    await handler._safe_run_llm_and_tts("test message")

    queued = []
    while not handler.output_queue.empty():
        item = await handler.output_queue.get()
        queued.append(item)

    assert len(queued) == 1
    assert isinstance(queued[0], AdditionalOutputs)
    assert "Simulated network crash" in queued[0].args[0]["content"]


# --------------------------------------------------------------------------
# Mic float32 must not be truncated to silence (live deaf-STT bug)
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_receive_float32_stereo_is_scaled_not_zeroed(monkeypatch):
    """media.get_audio_sample() returns float32 (N, 2) in [-1, 1]. Casting
    that to int16 zeros every sample — VAD never fires. Scale instead."""
    deps = type("D", (), {"head_wobbler": None, "movement_manager": None})()
    handler = LocalPipelineHandler(deps=deps, vad_mode=2, silence_duration_s=0.1, rms_threshold=100.0)
    handler.vad = None  # force RMS path so we can see energy

    # Loud-ish float speech (~0.2 FS) for ~600 ms at 16 kHz stereo
    n = int(0.6 * 16000)
    t = np.linspace(0, 40 * np.pi, n, dtype=np.float32)
    mono = (0.25 * np.sin(t)).astype(np.float32)
    stereo = np.stack([mono, mono], axis=-1)  # (N, 2)

    seen = []
    real_detect = handler._detect_speech

    def spy(chunk):
        samples = np.frombuffer(chunk, dtype=np.int16)
        seen.append(int(np.max(np.abs(samples))))
        return real_detect(chunk)

    monkeypatch.setattr(handler, "_detect_speech", spy)
    await handler.receive((16000, stereo))
    assert seen, "VAD never saw a chunk"
    assert max(seen) > 1000, f"float mic was zeroed (peak={max(seen)}); scale fix missing"


def test_to_pcm16_mono_scales_float_and_passes_int16():
    f = (np.array([0.5, -0.5, 0.0], dtype=np.float32))
    out = LocalPipelineHandler._to_pcm16_mono(f)
    assert out.dtype == np.int16 and int(out[0]) == 16383 and int(out[1]) == -16383
    i = np.array([1000, -2000], dtype=np.int16)
    assert np.array_equal(LocalPipelineHandler._to_pcm16_mono(i), i)
