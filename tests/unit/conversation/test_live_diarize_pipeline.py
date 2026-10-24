"""Live NeMo diarize — pipeline attach, moss text kept, tags never spoken."""

from __future__ import annotations

import importlib
import json
import logging
import sys
import types

import pytest

from reachy_subconscious_expression_app.conversation import live_diarize as ld
from reachy_subconscious_expression_app.conversation import remote_stt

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


@pytest.fixture
def isolate(monkeypatch):
    ld.reset_for_tests()
    monkeypatch.delenv(ld.DISCOVERY_ENV, raising=False)
    yield
    ld.reset_for_tests()
    monkeypatch.delenv(ld.DISCOVERY_ENV, raising=False)


def test_sanitize_strips_nemo_and_speaker_colon():
    assert "speaker" not in remote_stt.sanitize_tts_speaker_labels(
        "Speaker 1: Hello there."
    ).lower()
    assert "speaker" not in remote_stt.sanitize_tts_speaker_labels(
        "<speaker_2> Hello there."
    ).lower()
    out = remote_stt.sanitize_tts_speaker_labels("Speaker 12: Hi S01, I'm Reachy.")
    assert "S01" not in out
    assert "Speaker" not in out
    assert "Reachy" in out


@pytest.mark.asyncio
async def test_tts_never_speaks_live_labels(lp):
    h = _handler(lp)
    sent: list[str] = []

    async def spy(sentence, gen=None, target=None):
        sent.append(sentence)

    h._stream_tts_to = spy
    await h._stream_tts_sentence("Speaker 1: Hello there.")
    await h._stream_tts_sentence("<speaker_2> Hi, I'm Reachy.")
    joined = " ".join(sent)
    assert "Speaker" not in joined
    assert "speaker_2" not in joined.lower()
    assert "Hello there" in joined
    assert "Reachy" in joined


@pytest.mark.asyncio
async def test_nemo_label_prefixes_moss_text(lp, isolate, monkeypatch):
    monkeypatch.setenv(ld.DISCOVERY_ENV, "http://diarize-host.example:7861/connect")
    client = ld.get_client()
    client.handle_rtvi({
        "label": "rtvi-ai",
        "type": "user-transcription",
        "data": {"text": "<speaker_1> nemo said this", "final": True},
    })
    h = _handler(lp)
    payloads: list[dict] = []

    class _Rec:
        is_closed = False

        def stream(self, method, url, **kwargs):
            if "chat/completions" in str(url):
                payloads.append(kwargs.get("json") or {})
                return _FakeLLM()
            return _FakeTTS()

    h._http_client = _Rec()
    await h._respond_to_transcript("moss said this instead")
    assert h.conversation_history
    user = h.conversation_history[0]["content"]
    assert user.startswith("Speaker 1:")
    assert "moss said this instead" in user
    assert "nemo said this" not in user
    users = [m for m in payloads[0].get("messages", []) if m.get("role") == "user"]
    assert users
    assert users[0]["content"].startswith("Speaker 1:")
    assert "moss said this instead" in users[0]["content"]


@pytest.mark.asyncio
async def test_unset_env_leaves_moss_turn_unchanged(lp, isolate, monkeypatch):
    monkeypatch.delenv(ld.DISCOVERY_ENV, raising=False)
    h = _handler(lp)
    payloads: list[dict] = []

    class _Rec:
        is_closed = False

        def stream(self, method, url, **kwargs):
            if "chat/completions" in str(url):
                payloads.append(kwargs.get("json") or {})
                return _FakeLLM()
            return _FakeTTS()

    h._http_client = _Rec()
    await h._respond_to_transcript("hello there friend")
    assert h.conversation_history[0]["content"] == "hello there friend"


@pytest.mark.asyncio
async def test_diarize_timing_logged(lp, isolate, monkeypatch, caplog):
    monkeypatch.setenv(ld.DISCOVERY_ENV, "http://diarize-host.example:7861/connect")
    ld.get_client().handle_rtvi({
        "label": "rtvi-ai",
        "type": "user-transcription",
        "data": {"text": "<speaker_3> hi", "final": True},
    })
    h = _handler(lp)

    class _Rec:
        is_closed = False

        def stream(self, method, url, **kwargs):
            if "chat/completions" in str(url):
                return _FakeLLM()
            return _FakeTTS()

    h._http_client = _Rec()
    h._begin_turn_latency()
    with caplog.at_level(logging.INFO, logger=lp.logger.name):
        await h._respond_to_transcript("hello there friend")
    blob = " ".join(r.message for r in caplog.records)
    assert "diarize" in blob.lower()
    assert "speaker=3" in blob or "speakers=" in blob


def test_system_prompt_mentions_session_labels_and_renumber(lp):
    text = lp.LocalPipelineHandler._get_instructions(_handler(lp))
    low = text.lower()
    assert "speaker" in low
    assert "renumber" in low or "reset" in low
    assert "temporary" in low or "anonymous" in low
    assert "address" in low
    for phrase in ("go to sleep", "nap time", "goodnight"):
        assert phrase not in low


def test_preview_strips_speaker_colon(lp):
    preview = lp._preview_transcript("Speaker 1: Hello there friend", limit=24)
    assert "Speaker" not in preview
    assert "1:" not in preview


@pytest.mark.asyncio
async def test_pipeline_startup_noop_when_unset(lp, isolate, monkeypatch):
    monkeypatch.delenv(ld.DISCOVERY_ENV, raising=False)
    h = _handler(lp)
    await h.start_up()
    assert ld.get_client().state in ("closed", "disabled")
    await h.shutdown()
