"""Issue #155 — noise/filler filter, TTS hygiene, 8 s LLM connect, timing log.

TDD: structural transcript checks (not mode-phrase matching); barge-in
ignores noise/filler and uses a higher threshold; punctuation-only and
emoji-only chunks never go to TTS; connect timeout ~8 s with one fast
retry; one structured per-turn timing line with the listed fields.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import logging
import sys
import types

import httpx
import pytest

from reachy_subconscious_expression_app.conversation import barge_policy as bp

LP = "reachy_subconscious_expression_app.conversation.local_pipeline"


def _stub_modules(monkeypatch):
    try:
        import fastrtc  # noqa: F401
        import reachy_mini_conversation_app.conversation_handler  # noqa: F401
        return
    except Exception:
        pass

    class AdditionalOutputs:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs

    fr = types.ModuleType("fastrtc")
    fr.AdditionalOutputs = AdditionalOutputs
    root = types.ModuleType("reachy_mini_conversation_app")
    ch = types.ModuleType("reachy_mini_conversation_app.conversation_handler")

    class ConversationHandler:
        def __init__(self, *a, **k):
            pass

    ch.ConversationHandler = ConversationHandler
    ch.AudioFrame = ch.HandlerOutput = ch.QueueItem = object
    tools = types.ModuleType("reachy_mini_conversation_app.tools")
    ct = types.ModuleType("reachy_mini_conversation_app.tools.core_tools")
    ct.ToolDependencies = object
    ct.ALL_TOOLS = {}
    ct.ALL_TOOL_SPECS = []
    for name, mod in (
        ("fastrtc", fr),
        ("reachy_mini_conversation_app", root),
        ("reachy_mini_conversation_app.conversation_handler", ch),
        ("reachy_mini_conversation_app.tools", tools),
        ("reachy_mini_conversation_app.tools.core_tools", ct),
    ):
        monkeypatch.setitem(sys.modules, name, mod)


@pytest.fixture
def lp(monkeypatch):
    _stub_modules(monkeypatch)
    monkeypatch.delitem(sys.modules, LP, raising=False)
    mod = importlib.import_module(LP)
    yield mod
    sys.modules.pop(LP, None)


def _handler(lp):
    return lp.LocalPipelineHandler(
        deps=None, llm_url="http://llm.test/v1",
        tts_url="http://tts.test/v1/audio/speech",
        stt_url="http://stt.test/v1/audio/transcriptions",
        stt_fallback_url="http://stt-fb.test/v1/audio/transcriptions",
    )


# ---- noise / filler (structural, not mode-phrase matching) --------------


@pytest.mark.parametrize("text", [
    "[sniff]",
    "[clear throat]",
    "[laughter] [sniff]",
    "Okay.",
    "ok",
    "嗯。",
    "...",
    "?",
    "",
    "   ",
    ")",
])
def test_noise_and_filler_are_dropped_structurally(lp, text):
    assert lp.is_noise_or_filler_transcript(text) is True


@pytest.mark.parametrize("text", [
    "what time is it",
    "Reachy look at me",
    "please rest now",
    "yes",
    "no",
    "stop",
    "thank you",
])
def test_real_transcripts_are_not_noise(lp, text):
    assert lp.is_noise_or_filler_transcript(text) is False


def test_noise_filter_is_not_mode_phrase_matching(lp):
    src = inspect.getsource(lp.is_noise_or_filler_transcript).lower()
    for phrase in ("go to sleep", "nap time", "goodnight"):
        assert phrase not in src


@pytest.mark.asyncio
async def test_noise_transcript_starts_no_llm_turn(lp):
    h = _handler(lp)
    called: list[str] = []

    async def boom(text):
        called.append(text)

    h._run_llm_and_tts = boom
    await h._respond_to_transcript("[sniff]")
    await h._respond_to_transcript("Okay.")
    await h._respond_to_transcript("嗯。")
    assert called == []
    await h._respond_to_transcript("what time is it")
    assert called == ["what time is it"]


def test_barge_in_ignores_noise_and_filler():
    pol = bp.BargePolicy(bp.BargeConfig())
    assert pol.accept_transcript("[sniff]", now=50, last_barge_ts=0)[0] is False
    assert pol.accept_transcript("Okay.", now=50, last_barge_ts=0)[0] is False
    assert pol.accept_transcript("please stop that", now=50, last_barge_ts=0)[0] is True


def test_barge_threshold_is_higher_than_issue_61_defaults():
    c = bp.BargeConfig()
    assert c.min_ms >= 1000.0
    assert c.margin_db >= 8.0
    env = bp.BargeConfig.from_env()
    assert env.min_ms >= 1000.0
    assert env.margin_db >= 8.0


def test_short_background_still_skipped_during_reply():
    pol = bp.BargePolicy(bp.BargeConfig())
    frames = max(1, int(1.5 / 0.02))
    quiet = bp.UtteranceStats(
        duration_s=1.5, speech_frames=frames,
        sq_sum=frames * (0.04 * 32768.0) ** 2,
    )
    d = pol.decide(quiet, busy=True, ambient=None, now=10, last_barge_ts=0)
    assert d.action == bp.SKIP


# ---- TTS chunk hygiene --------------------------------------------------


@pytest.mark.parametrize("text", [")", "😊", "...", "?!?", "♪"])
def test_punct_or_emoji_only_is_not_speakable(lp, text):
    assert lp.is_speakable_tts_text(text) is False


def test_real_sentence_is_speakable(lp):
    assert lp.is_speakable_tts_text("Hello there.") is True


@pytest.mark.asyncio
async def test_punct_only_chunk_never_reaches_tts(lp):
    h = _handler(lp)
    sent: list[str] = []

    async def spy(sentence, gen=None, target=None):
        sent.append(sentence)

    h._stream_tts_to = spy
    await h._stream_tts_sentence(")")
    await h._stream_tts_sentence("😊")
    await h._stream_tts_sentence("Hello there.")
    assert sent == ["Hello there."]


# ---- LLM connect timeout + fast retry -----------------------------------


def test_llm_connect_timeout_is_about_eight_seconds(lp, monkeypatch):
    monkeypatch.delenv("LOCAL_LLM_CONNECT_S", raising=False)
    assert lp.llm_connect_timeout_s() == pytest.approx(8.0)
    t = lp.llm_httpx_timeout()
    assert t.connect == pytest.approx(8.0)
    assert t.read >= 12.0


@pytest.mark.asyncio
async def test_connect_error_retries_once_fast_then_fallback(lp, monkeypatch):
    monkeypatch.setenv("LOCAL_LLM_FIRST_CONTENT_S", "0.2")
    monkeypatch.setenv("LOCAL_LLM_STREAM_DEADLINE_S", "0.4")
    h = _handler(lp)
    spoken: list[str] = []
    timeouts: list = []
    hits = {"n": 0}

    async def capture(sentence, gen=None):
        spoken.append(sentence)

    class _Boom:
        is_closed = False

        def __init__(self, *a, **k):
            self.is_closed = False

        def stream(self, method, url, **kwargs):
            timeouts.append(kwargs.get("timeout"))
            hits["n"] += 1
            raise httpx.ConnectError("refused")

        async def aclose(self):
            self.is_closed = True

    monkeypatch.setattr(lp.httpx, "AsyncClient", _Boom)
    h._stream_tts_sentence = capture
    h._http_client = _Boom()
    t0 = asyncio.get_event_loop().time()
    await h._run_llm_and_tts("hello")
    elapsed = asyncio.get_event_loop().time() - t0
    assert hits["n"] == 2
    assert elapsed < 1.0
    assert any("trouble thinking" in s.lower() for s in spoken)
    conn = timeouts[0]
    assert isinstance(conn, httpx.Timeout)
    assert conn.connect == pytest.approx(8.0) or conn.connect == pytest.approx(
        lp.llm_connect_timeout_s())


def test_connect_timeout_does_not_hardcode_a_model(lp):
    src = inspect.getsource(lp.llm_httpx_timeout) + inspect.getsource(
        lp.LocalPipelineHandler._run_llm_and_tts)
    for name in ("gpt-oss", "qwen3.8-27b", "llama"):
        assert name not in src


# ---- per-turn timing log ------------------------------------------------


class _FakeTTS:
    status_code = 200
    headers = {"content-type": "application/octet-stream", "x-sample-rate": "16000"}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def aiter_bytes(self):
        yield b"\x00\x00" * 160


class _FakeLLM:
    status_code = 200
    headers = {"x-litellm-model-id": "test-model-id"}

    def __init__(self, text="Hello there."):
        self._text = text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def aiter_lines(self):
        yield "data: " + json.dumps({"choices": [{"delta": {"content": self._text}}]})
        yield "data: " + json.dumps({"choices": [{"delta": {}, "finish_reason": "stop"}]})
        yield "data: [DONE]"


@pytest.mark.asyncio
async def test_one_structured_timing_line_per_turn(lp, caplog):
    h = _handler(lp)

    class _Rec:
        is_closed = False

        def stream(self, method, url, **kwargs):
            if "chat/completions" in str(url):
                return _FakeLLM()
            return _FakeTTS()

    h._http_client = _Rec()
    with caplog.at_level(logging.INFO, logger=lp.logger.name):
        await h._run_llm_and_tts("Hello there friend")
    lines = [r.message for r in caplog.records if "Local pipeline turn " in r.message
             and "turn_id=" in r.message]
    assert len(lines) == 1, lines
    line = lines[0]
    for key in (
        "turn_id=", "t_speech_end=", "stt_ms=", "backend=",
        "llm_headers_ms=", "llm_ttft_ms=", "llm_total_ms=",
        "model_id=", "retry=", "stall_ms=", "synth_ms=", "audio_s=",
        "play_start=", "tts=", "voice=", "seed=", "preview=",
    ):
        assert key in line, line
    assert "test-model-id" in line
    assert "Hello there friend" not in line
    assert "secret" not in line.lower()
    assert "10.0." not in line
    assert "/home/" not in line
