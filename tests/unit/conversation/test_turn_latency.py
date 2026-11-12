"""Turn-latency contracts: remote-first STT, LLM caps, first-sentence TTS,
per-stage journal lines, and less-aggressive merge-cancel.

TDD for the local-pipeline reply-time work (REQ: speech-end → first audio
well under 5 s). Stubs the conversation-app modules only when they are not
installed, same as ``test_bargein_pipeline_61.py``.
"""
from __future__ import annotations

import asyncio
import importlib
import io
import json
import logging
import sys
import types
import wave
from unittest.mock import AsyncMock, MagicMock

import httpx
import numpy as np
import pytest

from reachy_subconscious_expression_app.conversation import barge_policy as bp
from reachy_subconscious_expression_app.conversation import onboard_stt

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


class _FakeModel:
    def __init__(self, text="hello reachy"):
        self.text, self.calls = text, []

    def transcribe(self, audio, **kw):
        self.calls.append((audio, kw))
        return iter([types.SimpleNamespace(text=f" {self.text} ")]), types.SimpleNamespace()


def _loader_for(model, log):
    def _load(name, threads, local_only):
        log.append((name, threads, local_only))
        return model
    return _load


@pytest.fixture
def fake_onboard(monkeypatch):
    model, loads = _FakeModel(), []
    monkeypatch.setattr(
        onboard_stt, "_shared",
        onboard_stt.OnboardWhisper("tiny.en", loader=_loader_for(model, loads)),
    )
    return model, loads


def _wav(seconds=0.5, rate=16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(
            (np.sin(np.linspace(0, 50, int(rate * seconds))) * 8000)
            .astype(np.int16).tobytes()
        )
    return buf.getvalue()


def _pcm_wav_24k(n_samples: int = 480) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(24000)
        pcm = (np.sin(np.linspace(0, 1, n_samples)) * 5000).astype(np.int16)
        wf.writeframes(pcm.tobytes())
    return buf.getvalue()


def _handler(lp, remote_text="remote words"):
    h = lp.LocalPipelineHandler(
        deps=None, llm_url="http://llm.test/v1",
        tts_url="http://tts.test/v1/audio/speech",
        stt_url="http://stt.test/v1/audio/transcriptions",
        stt_fallback_url="http://stt-fb.test/v1/audio/transcriptions",
    )
    h._transcribe_remote = AsyncMock(return_value=remote_text)
    return h


# ---------------------------------------------------------------------------
# STT routing — remote preferred; live auto does not call onboard
# ---------------------------------------------------------------------------

def test_remote_timeout_default_is_fast(monkeypatch):
    monkeypatch.delenv("LOCAL_STT_REMOTE_TIMEOUT_S", raising=False)
    assert onboard_stt.remote_timeout_s() == pytest.approx(2.0)
    monkeypatch.setenv("LOCAL_STT_REMOTE_TIMEOUT_S", "1.25")
    assert onboard_stt.remote_timeout_s() == pytest.approx(1.25)


def test_auto_mode_prefers_remote():
    assert onboard_stt.prefers_remote("auto") is True
    assert onboard_stt.prefers_remote("remote") is True
    assert onboard_stt.prefers_remote("onboard") is False


@pytest.mark.asyncio
async def test_auto_uses_remote_even_when_onboard_is_ready(lp, fake_onboard):
    model, _loads = fake_onboard
    h = _handler(lp)
    text = await h._transcribe_audio(_wav())
    assert text == "remote words"
    h._transcribe_remote.assert_awaited_once()
    assert model.calls == []


@pytest.mark.asyncio
async def test_auto_empty_remote_does_not_call_onboard(lp, fake_onboard):
    model, _loads = fake_onboard
    h = _handler(lp, remote_text="")
    text = await h._transcribe_audio(_wav())
    assert text == ""
    h._transcribe_remote.assert_awaited()
    assert model.calls == []


@pytest.mark.asyncio
async def test_auto_remote_timeout_does_not_call_onboard(lp, fake_onboard, monkeypatch):
    monkeypatch.setenv("LOCAL_STT_PRIMARY_TIMEOUT_S", "0.4")
    monkeypatch.setenv("LOCAL_STT_FALLBACK_TIMEOUT_S", "0.5")
    model, _loads = fake_onboard
    h = lp.LocalPipelineHandler(
        deps=None, llm_url="http://llm.test/v1",
        tts_url="http://tts.test/v1/audio/speech",
        stt_url="http://stt.test/v1/audio/transcriptions",
        stt_fallback_url="http://stt-fb.test/v1/audio/transcriptions",
    )
    seen = []

    def _read(t):
        return float(t.read) if isinstance(t, httpx.Timeout) else float(t)

    class FakeClient:
        is_closed = False

        async def post(self, url, **kwargs):
            seen.append((str(url), kwargs.get("timeout")))
            raise httpx.ReadTimeout("remote STT hung")

    h._http_client = FakeClient()
    text = await h._transcribe_audio(_wav())
    assert text == ""
    assert model.calls == []
    primary = [t for u, t in seen if "stt.test" in u]
    fallback = [t for u, t in seen if "stt-fb.test" in u]
    assert primary and all(_read(t) == pytest.approx(0.4) for t in primary)
    assert fallback and all(_read(t) == pytest.approx(0.5, abs=0.05) for t in fallback)


@pytest.mark.asyncio
async def test_onboard_mode_still_never_calls_remote(lp, fake_onboard, monkeypatch):
    monkeypatch.setenv(onboard_stt.MODE_ENV, "onboard")
    h = _handler(lp)
    text = await h._transcribe_audio(_wav())
    assert text == "hello reachy"
    h._transcribe_remote.assert_not_awaited()


# ---------------------------------------------------------------------------
# LLM: stream, max_tokens, no thinking, bounded history
# ---------------------------------------------------------------------------

def test_llm_payload_is_streamed_capped_and_not_thinking(lp, monkeypatch):
    monkeypatch.delenv("LOCAL_LLM_MAX_TOKENS", raising=False)
    monkeypatch.delenv("LOCAL_LLM_ENABLE_THINKING", raising=False)
    monkeypatch.delenv("LOCAL_LLM_HISTORY", raising=False)
    h = lp.LocalPipelineHandler(
        deps=None, llm_url="http://llm.test/v1",
        tts_url="http://tts.test/v1/audio/speech",
    )
    h.conversation_history = [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i}"}
        for i in range(20)
    ]
    payload = h._llm_request_payload("latest user")
    assert payload["stream"] is True
    assert 32 <= int(payload["max_tokens"]) <= 256
    extra = payload.get("extra_body") or {}
    assert extra.get("enable_thinking") is False
    assert extra.get("chat_template_kwargs", {}).get("enable_thinking") is False
    # system + bounded history, not the full 20-turn dump
    assert payload["messages"][0]["role"] == "system"
    assert len(payload["messages"]) <= 12


# ---------------------------------------------------------------------------
# TTS starts on the first sentence, before the LLM stream ends
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_tts_starts_on_first_sentence_before_llm_finishes(lp):
    h = lp.LocalPipelineHandler(
        deps=None, llm_url="http://llm.test/v1",
        tts_url="http://tts.test/v1/audio/speech",
    )
    first_tts = asyncio.Event()
    tts_before_rest = {"ok": False}
    wav_bytes = _pcm_wav_24k()

    class FakeLLM:
        status_code = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        async def aiter_lines(self):
            yield "data: " + json.dumps(
                {"choices": [{"delta": {"content": "Hello! "}}]}
            )
            await asyncio.sleep(0.05)
            tts_before_rest["ok"] = first_tts.is_set()
            yield "data: " + json.dumps(
                {"choices": [{"delta": {"content": "More later."}}]}
            )
            yield "data: [DONE]"

    class FakeTTS:
        status_code = 200

        async def __aenter__(self):
            first_tts.set()
            return self

        async def __aexit__(self, *a):
            pass

        async def aiter_bytes(self):
            yield wav_bytes

    mock_client = MagicMock()
    mock_client.is_closed = False

    def mock_stream(method, url, **kwargs):
        if "chat/completions" in str(url):
            return FakeLLM()
        return FakeTTS()

    mock_client.stream.side_effect = mock_stream
    h._http_client = mock_client

    await h._run_llm_and_tts("Hi")
    assert tts_before_rest["ok"] is True
    assert first_tts.is_set()


# ---------------------------------------------------------------------------
# Per-stage latency journal lines
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_latency_stages_logged_for_a_full_turn(lp, caplog, monkeypatch):
    h = lp.LocalPipelineHandler(
        deps=None, llm_url="http://llm.test/v1",
        tts_url="http://tts.test/v1/audio/speech",
    )
    h._transcribe_remote = AsyncMock(return_value="Are you talking to me?")

    wav_bytes = _pcm_wav_24k()

    class FakeLLM:
        status_code = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        async def aiter_lines(self):
            yield "data: " + json.dumps(
                {"choices": [{"delta": {"content": "Yes I am."}}]}
            )
            yield "data: [DONE]"

    class FakeTTS:
        status_code = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        async def aiter_bytes(self):
            yield wav_bytes

    mock_client = MagicMock()
    mock_client.is_closed = False

    def mock_stream(method, url, **kwargs):
        if "chat/completions" in str(url):
            return FakeLLM()
        return FakeTTS()

    mock_client.stream.side_effect = mock_stream
    h._http_client = mock_client

    caplog.set_level(logging.INFO)
    t = np.linspace(0, 40, 16000, endpoint=False)
    pcm = (np.sin(2 * np.pi * t) * 8000).astype(np.int16).tobytes()
    await h._process_turn(pcm)
    joined = "\n".join(r.getMessage() for r in caplog.records)
    assert "stage=stt" in joined
    assert "stage=llm_ttft" in joined
    assert "stage=tts_first_chunk" in joined
    assert "10.0." not in joined  # no LAN litter in the latency lines


# ---------------------------------------------------------------------------
# Merge-cancel: short fragments still join; complete utterances do not
# ---------------------------------------------------------------------------

def test_should_merge_short_fragment_within_gap():
    pol = bp.BargePolicy(bp.BargeConfig(merge_s=1.5, merge_max_first_s=0.9))
    first = bp.UtteranceStats(duration_s=0.5, start_ts=1.0, end_ts=1.5)
    later = bp.UtteranceStats(duration_s=0.8, start_ts=2.0, end_ts=2.8)
    assert pol.should_merge(first, later) is True


def test_should_not_merge_complete_first_utterance():
    pol = bp.BargePolicy(bp.BargeConfig(merge_s=1.5, merge_max_first_s=0.9))
    first = bp.UtteranceStats(duration_s=1.6, start_ts=1.0, end_ts=2.6)
    later = bp.UtteranceStats(duration_s=0.8, start_ts=3.0, end_ts=3.8)
    assert pol.should_merge(first, later) is False


def test_merge_max_first_s_from_env(monkeypatch):
    monkeypatch.setenv("REACHY_BARGE_MERGE_MAX_FIRST_S", "1.2")
    c = bp.BargeConfig.from_env()
    assert c.merge_max_first_s == pytest.approx(1.2)


@pytest.mark.asyncio
async def test_complete_utterance_is_not_cancelled_by_followup(lp):
    """A finished 1.5 s utterance keeps its STT running; #61 merge stays
    for short fragments only."""
    h = lp.LocalPipelineHandler(
        deps=None, llm_url="http://llm.test/v1",
        tts_url="http://tts.test/v1/audio/speech",
    )
    h._ambient_path = None
    seen = []

    async def fake_process(a):
        seen.append(len(a))
        await asyncio.sleep(10)

    h._process_turn = fake_process
    t = 100.0
    h._now = lambda: t
    s1 = bp.UtteranceStats(
        duration_s=1.5, speech_frames=75,
        sq_sum=75 * (0.05 * 32768.0) ** 2,
        start_ts=t - 1.5, end_ts=t,
    )
    audio1 = b"\x00\x01" * int(16000 * 1.5)
    h._trigger_turn_processing(audio1, stats=s1)
    await asyncio.sleep(0)
    first = h._current_turn_task
    t = 101.1
    h._now = lambda: t
    s2 = bp.UtteranceStats(
        duration_s=0.8, speech_frames=40,
        sq_sum=40 * (0.05 * 32768.0) ** 2,
        start_ts=s1.end_ts + 0.6, end_ts=t,
    )
    audio2 = b"\x00\x01" * int(16000 * 0.8)
    h._trigger_turn_processing(audio2, stats=s2)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert first is not None and not first.cancelled()
    assert seen == [len(audio1)]
    first.cancel()
    if h._current_turn_task is not None and h._current_turn_task is not first:
        h._current_turn_task.cancel()
    if h._candidate_task is not None:
        h._candidate_task.cancel()


@pytest.mark.asyncio
async def test_short_fragment_still_merges(lp):
    """#61: a 0.5 s fragment plus a close follow-up still join."""
    h = lp.LocalPipelineHandler(
        deps=None, llm_url="http://llm.test/v1",
        tts_url="http://tts.test/v1/audio/speech",
    )
    h._ambient_path = None
    seen = []

    async def fake_process(a):
        seen.append(len(a))
        await asyncio.sleep(10)

    h._process_turn = fake_process
    t = 100.0
    h._now = lambda: t
    s1 = bp.UtteranceStats(
        duration_s=0.5, speech_frames=25,
        sq_sum=25 * (0.05 * 32768.0) ** 2,
        start_ts=t - 0.5, end_ts=t,
    )
    audio1 = b"\x00\x01" * int(16000 * 0.5)
    h._trigger_turn_processing(audio1, stats=s1)
    await asyncio.sleep(0)
    first = h._current_turn_task
    t = 100.6
    h._now = lambda: t
    s2 = bp.UtteranceStats(
        duration_s=0.8, speech_frames=40,
        sq_sum=40 * (0.05 * 32768.0) ** 2,
        start_ts=s1.end_ts + 0.4, end_ts=t,
    )
    audio2 = b"\x00\x01" * int(16000 * 0.8)
    h._trigger_turn_processing(audio2, stats=s2)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert first is not None and first.cancelled()
    assert seen == [len(audio1), len(audio1) + len(audio2)]
    if h._current_turn_task is not None:
        h._current_turn_task.cancel()
