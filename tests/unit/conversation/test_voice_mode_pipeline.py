"""Local pipeline honours voice_mode without changing the default path."""

from __future__ import annotations

import importlib
import sys
import types

import pytest

from reachy_subconscious_expression_app.conversation import voice_mode as vm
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
    _stub_modules(monkeypatch)
    monkeypatch.delitem(sys.modules, LP, raising=False)
    mod = importlib.import_module(LP)
    yield mod
    sys.modules.pop(LP, None)
    us._cache["key"] = None
    us._cache["data"] = {}


def _handler(lp):
    return lp.LocalPipelineHandler(
        deps=None, llm_url="http://llm.test/v1",
        tts_url="http://tts.test/v1/audio/speech",
        stt_url="http://stt.test/v1/audio/transcriptions",
        stt_fallback_url="http://stt-fb.test/v1/audio/transcriptions",
    )


@pytest.mark.asyncio
async def test_default_start_up_does_not_open_pipecat(lp, monkeypatch):
    opened = []

    async def boom(*a, **k):
        opened.append(True)

    monkeypatch.setattr(
        "reachy_subconscious_expression_app.conversation.pipecat_client.start_for_conversation",
        boom,
        raising=False,
    )
    h = _handler(lp)
    await h.start_up()
    try:
        assert opened == []
        assert h._voice_session.path == "local"
        assert h._voice_session.fail_closed is False
    finally:
        await h.shutdown()


@pytest.mark.asyncio
async def test_diarize_mode_blocks_turn_without_calling_stt(lp):
    h = _handler(lp)
    h._voice_session = vm.VoiceSession(
        mode=vm.MODE_DIARIZE,
        path="blocked",
        speak=vm.DIARIZE_UNAVAILABLE_LINE,
        fail_closed=True,
        diarizer="moss",
        log="down",
    )
    spoken: list[str] = []

    async def speak(line, *a, **k):
        spoken.append(line)

    h._stream_tts_sentence = speak
    h._transcribe_audio = lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("plain STT must not run")
    )
    audio = b"\x00\x00" * 320
    await h._process_turn(audio)
    assert spoken == [vm.DIARIZE_UNAVAILABLE_LINE]
