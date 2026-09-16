"""Unit tests for LocalPipelineHandler and local conversation pipeline."""

from __future__ import annotations

import asyncio
import io
import json
import wave
from unittest.mock import AsyncMock, MagicMock, patch

from fastrtc import AdditionalOutputs
import httpx
import numpy as np
import pytest

from reachy_subconscious_expression_app.conversation import tool_catalog
from reachy_subconscious_expression_app.conversation.local_pipeline import (
    LocalPipelineHandler,
    SentenceChunker,
    normalize_tts_model,
)


@pytest.fixture(autouse=True)
def _reset_tool_catalog():
    tool_catalog.reset()
    yield
    tool_catalog.reset()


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
    handler = LocalPipelineHandler(deps=deps)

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
    handler = LocalPipelineHandler(deps=deps)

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


@pytest.mark.asyncio
async def test_breeze_raw_pcm_stream_without_wav_header():
    """stream_format=audio returns raw s16le PCM, not RIFF/WAV."""
    deps = DummyDeps()
    handler = LocalPipelineHandler(deps=deps)
    pcm = (np.sin(np.linspace(0, 1, 480)) * 5000).astype(np.int16).tobytes()

    class FakePCMStream:
        status_code = 200
        headers = {"content-type": "application/octet-stream"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def aiter_bytes(self):
            yield pcm[:40]
            yield pcm[40:]

    mock_client = MagicMock()
    mock_client.stream.return_value = FakePCMStream()
    mock_client.is_closed = False
    handler._http_client = mock_client

    await handler._stream_tts_sentence("Hello from PCM.")

    frames = []
    while not handler.output_queue.empty():
        frames.append(await handler.output_queue.get())
    assert frames
    sr, arr = frames[0]
    assert sr == 24000
    assert arr.dtype == np.int16
    assert arr.shape[0] == 1
    total = sum(item[1].size for item in frames)
    assert total == 480


@pytest.mark.asyncio
async def test_breeze_sse_speech_audio_delta():
    deps = DummyDeps()
    handler = LocalPipelineHandler(deps=deps)
    pcm = (np.arange(32, dtype=np.int16)).tobytes()
    b64 = __import__("base64").b64encode(pcm).decode("ascii")
    lines = [
        "data: " + json.dumps({"type": "speech.audio.delta", "audio": b64}),
        "data: " + json.dumps({"type": "speech.audio.done", "timing": {"ttft_ms": 12}}),
        "data: [DONE]",
    ]

    class FakeSSEStream:
        status_code = 200
        headers = {"content-type": "text/event-stream; charset=utf-8"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def aiter_lines(self):
            for line in lines:
                yield line

    mock_client = MagicMock()
    mock_client.stream.return_value = FakeSSEStream()
    mock_client.is_closed = False
    handler._http_client = mock_client

    await handler._stream_tts_sentence("Hello from SSE.")

    frames = []
    while not handler.output_queue.empty():
        frames.append(await handler.output_queue.get())
    assert frames
    _, arr = frames[0]
    assert arr.reshape(-1).tolist() == list(range(32))


@pytest.mark.asyncio
async def test_breeze_streaming_failure_falls_back_to_wav():
    deps = DummyDeps()
    handler = LocalPipelineHandler(deps=deps)
    wav_bytes = _make_dummy_wav_bytes(24000, 480)
    calls = {"n": 0}

    class FakeFailStream:
        status_code = 500
        headers = {"content-type": "application/json"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def aread(self):
            return b'{"error":{"message":"speech streaming requires a model configured with mode=streaming"}}'

    class FakeWavStream:
        status_code = 200
        headers = {"content-type": "audio/wav"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def aiter_bytes(self):
            yield wav_bytes

    def mock_stream(method, url, **kwargs):
        calls["n"] += 1
        payload = kwargs.get("json") or {}
        if payload.get("stream"):
            return FakeFailStream()
        return FakeWavStream()

    mock_client = MagicMock()
    mock_client.stream.side_effect = mock_stream
    mock_client.is_closed = False
    handler._http_client = mock_client

    await handler._stream_tts_sentence("Fallback please.")
    assert calls["n"] == 2
    queued = []
    while not handler.output_queue.empty():
        queued.append(await handler.output_queue.get())
    assert any(isinstance(item, tuple) for item in queued)


def test_normalize_tts_model_aliases():
    assert normalize_tts_model("breeze") == "breeze-stream"
    assert normalize_tts_model("breeze-tts") == "breeze-stream"
    assert normalize_tts_model("breeze-stream") == "breeze-stream"
    assert normalize_tts_model("custom-voice") == "custom-voice"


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


class _PingTool:
    name = "desk_ping"
    description = "Ping."
    parameters_schema = {"type": "object", "properties": {}}

    def spec(self):
        return {
            "type": "function",
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters_schema,
        }

    async def __call__(self, deps, **kwargs):
        return {"pong": True}


@pytest.mark.asyncio
async def test_local_pipeline_runs_catalog_tools_then_speaks():
    tool_catalog.register(_PingTool())
    deps = DummyDeps()
    handler = LocalPipelineHandler(deps=deps)
    wav_bytes = _make_dummy_wav_bytes(24000, 480)

    tool_round = [
        "data: " + json.dumps({
            "choices": [{
                "delta": {
                    "tool_calls": [{
                        "index": 0,
                        "id": "call-1",
                        "type": "function",
                        "function": {"name": "desk_ping", "arguments": "{}"},
                    }]
                }
            }]
        }),
        "data: [DONE]",
    ]
    speak_round = [
        "data: " + json.dumps({"choices": [{"delta": {"content": "Pong!"}}]}),
        "data: [DONE]",
    ]
    llm_calls = {"n": 0}

    class FakeLLM:
        def __init__(self, lines):
            self.status_code = 200
            self._lines = lines

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def aiter_lines(self):
            for line in self._lines:
                yield line

    class FakeTTS:
        status_code = 200
        headers = {"content-type": "audio/wav"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def aiter_bytes(self):
            yield wav_bytes

    def mock_stream(method, url, **kwargs):
        if "chat/completions" in url:
            llm_calls["n"] += 1
            payload = kwargs.get("json") or {}
            assert payload.get("tools")
            if llm_calls["n"] == 1:
                return FakeLLM(tool_round)
            return FakeLLM(speak_round)
        return FakeTTS()

    mock_client = MagicMock()
    mock_client.stream.side_effect = mock_stream
    mock_client.is_closed = False
    handler._http_client = mock_client

    await handler._run_llm_and_tts("ping the desk")
    assert llm_calls["n"] == 2
    assert any("Pong!" in msg["content"] for msg in handler.conversation_history)
    queued = []
    while not handler.output_queue.empty():
        queued.append(await handler.output_queue.get())
    assert any(isinstance(item, tuple) for item in queued)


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
