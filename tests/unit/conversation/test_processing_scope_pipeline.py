"""processing_scope gates on the live chat pipeline (TDD)."""

from __future__ import annotations

import importlib
import json
import socket
import sys
import types

import pytest

from reachy_subconscious_expression_app.core import processing_scope as ps
from reachy_subconscious_expression_app.core import user_settings as us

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
def lp(monkeypatch, tmp_path):
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "us.json"))
    us._cache["key"] = None
    us._cache["data"] = {}
    ps.reset_unavailable_notice()
    _stub_modules(monkeypatch)
    monkeypatch.delitem(sys.modules, LP, raising=False)
    mod = importlib.import_module(LP)
    yield mod
    sys.modules.pop(LP, None)
    us._cache["key"] = None
    ps.reset_unavailable_notice()


def _handler(lp):
    return lp.LocalPipelineHandler(
        deps=None, llm_url="http://127.0.0.1:9/v1",
        tts_url="http://127.0.0.1:9/v1/audio/speech",
        stt_url="http://127.0.0.1:9/v1/audio/transcriptions",
        stt_fallback_url="http://127.0.0.1:9/v1/audio/transcriptions",
    )


class _FakeTTS:
    status_code = 200
    headers = {"content-type": "application/octet-stream"}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def aiter_bytes(self):
        yield b"\x00\x00" * 32


class _FakeLLM:
    status_code = 200
    headers = {"x-litellm-model-id": "test-model-id"}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def aiter_lines(self):
        yield "data: " + json.dumps({"choices": [{"delta": {"content": "Hi."}}]})
        yield "data: [DONE]"


@pytest.mark.asyncio
async def test_device_scope_skips_remote_stt(lp, monkeypatch):
    from reachy_subconscious_expression_app.conversation import onboard_stt
    ps.set_scope("device")
    assert onboard_stt.stt_mode() == "onboard"
    h = _handler(lp)
    called = []

    async def boom(*a, **k):
        called.append("remote")
        return "should-not"

    monkeypatch.setattr(h, "_transcribe_remote", boom)

    async def onboard(*a, **k):
        return "hello onboard"

    monkeypatch.setattr(h, "_transcribe_onboard", onboard)
    pcm = (b"\x00\x40" * 1600)
    text = await h._transcribe_audio(h._pcm_to_wav(pcm))
    assert called == []
    assert text == "hello onboard"


@pytest.mark.asyncio
async def test_device_scope_llm_does_not_open_sockets(lp, monkeypatch):
    ps.set_scope("device")
    h = _handler(lp)
    hits = []

    def boom(*a, **k):
        hits.append("socket")
        raise AssertionError("device chat must not connect")

    monkeypatch.setattr(socket, "create_connection", boom)

    class _Rec:
        is_closed = False

        def stream(self, *a, **k):
            hits.append("http")
            raise AssertionError("device chat must not HTTP")

    h._http_client = _Rec()
    spoken = []

    async def spy(sentence, gen=None, target=None):
        spoken.append(sentence)

    h._stream_tts_sentence = spy
    ok = await h._run_llm_and_tts("hello there friend")
    assert ok is False
    assert hits == []
    assert spoken
    assert "offline" in spoken[0].lower() or "can't chat" in spoken[0].lower()


@pytest.mark.asyncio
async def test_lan_scope_drops_cloud_fallback_model(lp, monkeypatch):
    ps.set_scope("lan")
    monkeypatch.setenv("LOCAL_LLM_MODEL", "qwen3.8-27b")
    monkeypatch.setenv("LOCAL_LLM_FALLBACK_MODEL", "gemini-3.5-flash-lite")
    h = _handler(lp)
    models = []

    class _Rec:
        is_closed = False

        def stream(self, method, url, **kwargs):
            models.append((kwargs.get("json") or {}).get("model"))
            return _FakeLLM()

    h._http_client = _Rec()

    async def spy(sentence, gen=None, target=None):
        return None

    h._stream_tts_to = spy
    await h._run_llm_and_tts("hello there friend")
    assert "gemini-3.5-flash-lite" not in models
    assert "qwen3.8-27b" in models


@pytest.mark.asyncio
async def test_device_scope_tts_does_not_http(lp, monkeypatch):
    ps.set_scope("device")
    h = _handler(lp)
    http = []

    async def boom(*a, **k):
        http.append("http")
        raise AssertionError("device TTS must not HTTP")

    h._stream_tts_to = boom
    onboard = []

    async def local(sentence, gen=None):
        onboard.append(sentence)

    h._stream_tts_onboard = local
    await h._stream_tts_sentence("hello there friend")
    assert http == []
    assert onboard == ["hello there friend"]
