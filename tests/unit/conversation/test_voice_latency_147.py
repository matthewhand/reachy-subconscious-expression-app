"""Issue #147 — MOSS timeouts, no live onboard tiny.en, pinned Breeze, speak-then-sleep.

TDD: split httpx timeout; no fallback while a connected primary is in flight;
auto chat does not call onboard; every hub TTS payload shares one voice;
mode-tool confirmation is queued before the guardian sleep verb.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import io
import json
import sys
import types
import wave

import httpx
import numpy as np
import pytest

from reachy_subconscious_expression_app.conscious import conv_mode_tool as cmt
from reachy_subconscious_expression_app.conscious.conv_mode_tool import SetModeTool
from reachy_subconscious_expression_app.conversation import onboard_stt, remote_stt
from reachy_subconscious_expression_app.core import live_contracts
from reachy_subconscious_expression_app.tts import network_config, speech_target as st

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


def _wav(seconds=0.2, rate=16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(
            (np.sin(np.linspace(0, 20, int(rate * seconds))) * 8000)
            .astype(np.int16).tobytes()
        )
    return buf.getvalue()


def test_primary_httpx_timeout_is_short_connect_long_read(monkeypatch):
    monkeypatch.delenv(remote_stt.PRIMARY_TIMEOUT_ENV, raising=False)
    monkeypatch.delenv(remote_stt.CONNECT_TIMEOUT_ENV, raising=False)
    monkeypatch.delenv("LOCAL_STT_REMOTE_TIMEOUT_S", raising=False)
    t = remote_stt.primary_httpx_timeout()
    assert isinstance(t, httpx.Timeout)
    assert 0.5 <= float(t.connect) <= 1.0
    assert 8.0 <= float(t.read) <= 10.0
    assert float(t.write) == pytest.approx(5.0)
    assert float(t.pool) == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_connected_primary_is_not_abandoned_for_fallback(lp):
    h = _handler(lp)
    seen: list[str] = []

    class FakeClient:
        is_closed = False

        async def post(self, url, **kwargs):
            seen.append(str(url))
            timeout = kwargs.get("timeout")
            assert isinstance(timeout, httpx.Timeout)
            if "stt.test" in str(url):
                await asyncio.sleep(0.05)
                class _R:
                    status_code = 200
                    text = "ok"

                    def json(self):
                        return {"text": "moss kept the slot"}
                return _R()
            raise AssertionError("fallback must not start while primary connected")

    h._http_client = FakeClient()
    text = await h._transcribe_remote(_wav())
    assert text == "moss kept the slot"
    assert all("stt-fb.test" not in u for u in seen)


@pytest.mark.asyncio
async def test_connect_error_still_falls_back(lp):
    h = _handler(lp)

    class FakeClient:
        is_closed = False

        async def post(self, url, **kwargs):
            if "stt.test" in str(url):
                raise httpx.ConnectError("moss refused")
            class _R:
                status_code = 200
                text = "ok"

                def json(self):
                    return {"text": "whisper fallback"}
            return _R()

    h._http_client = FakeClient()
    assert await h._transcribe_remote(_wav()) == "whisper fallback"
    assert h._last_stt_backend == "fallback"


@pytest.mark.asyncio
async def test_auto_chat_does_not_call_onboard(lp, monkeypatch):
    monkeypatch.delenv(onboard_stt.MODE_ENV, raising=False)
    h = _handler(lp)

    async def empty_remote(*_a, **_k):
        return ""

    h._transcribe_remote = empty_remote
    called = []

    async def boom(*_a, **_k):
        called.append(True)
        return "tiny hallucinated thank you"

    h._transcribe_onboard = boom
    assert await h._transcribe_audio(_wav()) == ""
    assert called == []


def test_speech_target_repr_masks_key():
    t = st.SpeechTarget(
        provider="audiocpp", url="u", key="super-secret-tts-key", model="breeze",
    )
    blob = repr(t)
    assert "super-secret-tts-key" not in blob
    assert "redacted" in blob.lower() or "***" in blob


def test_hub_payload_pins_voice_and_seed(monkeypatch):
    monkeypatch.delenv(network_config.VOICE_ENV, raising=False)
    monkeypatch.delenv(network_config.SEED_ENV, raising=False)
    monkeypatch.delenv(network_config.REF_WAV_ENV, raising=False)
    monkeypatch.delenv(network_config.REF_TEXT_ENV, raising=False)
    t = st.SpeechTarget(provider="audiocpp", url="u", model="breeze")
    a = t.payload("Hello there.")
    b = t.payload("Second sentence.")
    assert a["voice"] == b["voice"] == network_config.DEFAULT_TTS_VOICE
    assert a["seed"] == b["seed"] == network_config.DEFAULT_TTS_SEED
    assert "reference_audio" not in a


def test_hub_payload_uses_configured_voice(monkeypatch):
    monkeypatch.setenv(network_config.VOICE_ENV, "reachy-breeze")
    monkeypatch.setenv(network_config.SEED_ENV, "11")
    t = st.SpeechTarget(provider="audiocpp", url="u", model="breeze")
    body = t.payload("Hi")
    assert body["voice"] == "reachy-breeze"
    assert body["seed"] == 11


def test_hub_payload_includes_reference_when_configured(monkeypatch, tmp_path):
    clip = tmp_path / "ref.wav"
    clip.write_bytes(b"RIFF\x00\x00\x00\x00WAVEfmt ")
    monkeypatch.setenv(network_config.REF_WAV_ENV, str(clip))
    monkeypatch.setenv(network_config.REF_TEXT_ENV, "a short reference line")
    t = st.SpeechTarget(provider="audiocpp", url="u", model="breeze")
    body = t.payload("Hi")
    assert body.get("reference_text") == "a short reference line"
    assert body.get("reference_audio")
    assert "home" not in json.dumps(body).lower()


def test_non_wav_reference_is_not_sent(monkeypatch, tmp_path):
    clip = tmp_path / "notes.txt"
    clip.write_bytes(b"not a wave file")
    monkeypatch.setenv(network_config.REF_WAV_ENV, str(clip))
    monkeypatch.delenv(network_config.REF_TEXT_ENV, raising=False)
    t = st.SpeechTarget(provider="audiocpp", url="u", model="breeze")
    assert "reference_audio" not in t.payload("Hi")


def test_pipeline_default_target_wires_network_voice(lp, monkeypatch):
    monkeypatch.setenv(network_config.VOICE_ENV, "reachy-breeze")
    h = _handler(lp)
    target = h._default_speech_target()
    body = target.payload("Wake greeting")
    assert body["voice"] == "reachy-breeze"
    assert body["seed"] == network_config.network_seed()


def test_no_phrase_matching_in_mode_or_pipeline(lp):
    for meth in (
        lp.LocalPipelineHandler._run_llm_and_tts,
        lp.LocalPipelineHandler._apply_tool_calls,
    ):
        src = inspect.getsource(meth).lower()
        for phrase in ("go to sleep", "nap time", "goodnight"):
            assert phrase not in src


class _FakeLLM:
    def __init__(self, lines):
        self.status_code = 200
        self._lines = list(lines)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def aiter_lines(self):
        for line in self._lines:
            yield line


class _FakeTTS:
    status_code = 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def aiter_bytes(self):
        yield b"\x00\x00" * 48


def _sse(obj) -> str:
    return "data: " + json.dumps(obj)


@pytest.mark.asyncio
async def test_mode_tool_queues_audio_before_sleep_verb(
        lp, tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_GUARDIAN_REQUEST_FILE", str(tmp_path / "req.txt"))
    monkeypatch.delenv("REACHY_SLEEP_LOCK", raising=False)
    from reachy_subconscious_expression_app.behaviours import estop_latch, sleep_lock
    if sleep_lock.is_locked():
        sleep_lock.unlock(reason="test")
    if estop_latch.is_latched():
        estop_latch.clear(reason="test")

    import reachy_mini_conversation_app.tools.core_tools as core
    saved = (dict(getattr(core, "ALL_TOOLS", {})),
             list(getattr(core, "ALL_TOOL_SPECS", [])))
    tool = SetModeTool()
    core.ALL_TOOLS = {**getattr(core, "ALL_TOOLS", {}), tool.name: tool}
    core.ALL_TOOL_SPECS = (
        [s for s in getattr(core, "ALL_TOOL_SPECS", []) if s.get("name") != "set_mode"]
        + [tool.spec()]
    )
    try:
        h = _handler(lp)
        h.conversation_history = [{"role": "user", "content": "please rest"}]
        order: list[str] = []

        async def capture(sentence, gen=None):
            order.append("tts")
            req = live_contracts.guardian_request_file()
            if req.exists() and req.stat().st_size:
                order.append("verb-too-early")

        h._stream_tts_sentence = capture
        streams = [
            [
                _sse({"choices": [{"delta": {"tool_calls": [{
                    "index": 0, "id": "call_sleep", "type": "function",
                    "function": {"name": "set_mode",
                                 "arguments": '{"mode":"sleep"}'},
                }]}}]}),
                _sse({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}),
                "data: [DONE]",
            ],
            [
                _sse({"choices": [{"delta": {"content": "Okay, sleeping."}}]}),
                _sse({"choices": [{"delta": {}, "finish_reason": "stop"}]}),
                "data: [DONE]",
            ],
        ]

        class _Client:
            is_closed = False

            def stream(self, method, url, **kwargs):
                if "chat/completions" in str(url):
                    return _FakeLLM(streams.pop(0))
                return _FakeTTS()

        h._http_client = _Client()
        await h._run_llm_and_tts("please rest")
        got = live_contracts.drain_guardian_requests(
            live_contracts.guardian_request_file())
        assert "tts" in order
        assert "verb-too-early" not in order
        assert got and got[0][0] == live_contracts.VERB_SLEEP
    finally:
        core.ALL_TOOLS, core.ALL_TOOL_SPECS = saved


@pytest.mark.asyncio
async def test_defer_ops_are_isolated_per_task():
    seen: list[str] = []

    async def keep():
        cmt.defer_mode_writes(True)
        cmt._maybe_defer(lambda: seen.append("keep") or True)
        await asyncio.sleep(0.05)
        cmt.flush_deferred_mode_writes()
        cmt.defer_mode_writes(False)

    async def drop():
        await asyncio.sleep(0.01)
        cmt.defer_mode_writes(True)
        cmt._maybe_defer(lambda: seen.append("drop") or True)
        cmt.defer_mode_writes(False)

    await asyncio.gather(keep(), drop())
    assert seen == ["keep"]


@pytest.mark.asyncio
async def test_barge_in_discards_deferred_sleep(lp, tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_GUARDIAN_REQUEST_FILE", str(tmp_path / "req.txt"))
    monkeypatch.delenv("REACHY_SLEEP_LOCK", raising=False)
    from reachy_subconscious_expression_app.behaviours import estop_latch, sleep_lock
    if sleep_lock.is_locked():
        sleep_lock.unlock(reason="test")
    if estop_latch.is_latched():
        estop_latch.clear(reason="test")

    import reachy_mini_conversation_app.tools.core_tools as core
    saved = (dict(getattr(core, "ALL_TOOLS", {})),
             list(getattr(core, "ALL_TOOL_SPECS", [])))
    tool = SetModeTool()
    core.ALL_TOOLS = {**getattr(core, "ALL_TOOLS", {}), tool.name: tool}
    core.ALL_TOOL_SPECS = (
        [s for s in getattr(core, "ALL_TOOL_SPECS", []) if s.get("name") != "set_mode"]
        + [tool.spec()]
    )
    try:
        h = _handler(lp)
        h.conversation_history = [{"role": "user", "content": "please rest"}]
        follow_started = asyncio.Event()

        class _HangFollow:
            status_code = 200

            async def __aenter__(self):
                follow_started.set()
                return self

            async def __aexit__(self, *a):
                return False

            async def aiter_lines(self):
                await asyncio.sleep(30)
                yield _sse({"choices": [{"delta": {"content": "nope"}}]})

        streams = [
            [
                _sse({"choices": [{"delta": {"tool_calls": [{
                    "index": 0, "id": "call_sleep", "type": "function",
                    "function": {"name": "set_mode",
                                 "arguments": '{"mode":"sleep"}'},
                }]}}]}),
                _sse({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}),
                "data: [DONE]",
            ],
        ]

        class _Client:
            is_closed = False

            def stream(self, method, url, **kwargs):
                if "chat/completions" in str(url):
                    if streams:
                        return _FakeLLM(streams.pop(0))
                    return _HangFollow()
                return _FakeTTS()

        h._http_client = _Client()
        task = asyncio.create_task(h._run_llm_and_tts("please rest"))
        await asyncio.wait_for(follow_started.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        got = live_contracts.drain_guardian_requests(
            live_contracts.guardian_request_file())
        assert got == []
    finally:
        core.ALL_TOOLS, core.ALL_TOOL_SPECS = saved
        cmt.defer_mode_writes(False)
