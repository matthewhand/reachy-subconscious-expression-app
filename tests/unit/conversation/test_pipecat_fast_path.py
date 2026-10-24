"""pipecat_fast is a real voice path: skip local STT/LLM/TTS, play remote."""

from __future__ import annotations

import importlib
import sys
import types

import numpy as np
import pytest

from reachy_subconscious_expression_app.conversation import pipecat_client as pc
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
    vm.clear_session_override()
    _stub_modules(monkeypatch)
    monkeypatch.delitem(sys.modules, LP, raising=False)
    mod = importlib.import_module(LP)
    yield mod
    sys.modules.pop(LP, None)
    vm.clear_session_override()
    us._cache["key"] = None
    us._cache["data"] = {}
    pc.reset_for_tests()


def _handler(lp):
    return lp.LocalPipelineHandler(
        deps=None, llm_url="http://llm.test/v1",
        tts_url="http://tts.test/v1/audio/speech",
        stt_url="http://stt.test/v1/audio/transcriptions",
        stt_fallback_url="http://stt-fb.test/v1/audio/transcriptions",
    )


@pytest.mark.asyncio
async def test_pipecat_mode_does_not_call_local_stt_or_llm(lp):
    h = _handler(lp)
    h._voice_session = vm.VoiceSession(
        mode=vm.MODE_PIPECAT, path="pipecat", speak=None, fail_closed=False,
    )

    called: list[str] = []

    async def boom_stt(*a, **k):
        called.append("stt")
        return "should not be used"

    async def boom_llm(*a, **k):
        called.append("llm")
        return False

    h._transcribe_audio = boom_stt
    h._run_llm_and_tts = boom_llm
    await h._process_turn(b"\x00\x00" * 320)
    assert called == []


@pytest.mark.asyncio
async def test_pipecat_remote_pcm_is_queued_for_playback(lp):
    h = _handler(lp)
    h._voice_session = vm.VoiceSession(
        mode=vm.MODE_PIPECAT, path="pipecat", speak=None, fail_closed=False,
    )
    pcm = (np.arange(960, dtype=np.int16) % 180).tobytes()
    await h._queue_pipecat_playback(pcm, 48000)
    assert not h.output_queue.empty()
    item = h.output_queue.get_nowait()
    assert isinstance(item, tuple)
    sr, chunk = item
    assert int(sr) in (h.SAMPLE_RATE, 48000)
    assert np.asarray(chunk).size > 0


@pytest.mark.asyncio
async def test_pipecat_fallback_spoken_once_then_local_path(lp):
    h = _handler(lp)
    h._voice_session = vm.VoiceSession(
        mode=vm.MODE_PIPECAT,
        path="local",
        speak=vm.PIPECAT_FALLBACK_LINE,
        fail_closed=False,
        log="pipecat unavailable",
    )
    spoken: list[str] = []

    async def speak(line, *a, **k):
        spoken.append(line)

    transcribes = 0

    async def transcribe(*a, **k):
        nonlocal transcribes
        transcribes += 1
        return ""

    h._stream_tts_sentence = speak
    h._transcribe_audio = transcribe
    audio = b"\x00\x00" * 320
    await h._process_turn(audio)
    await h._process_turn(audio)
    assert spoken == [vm.PIPECAT_FALLBACK_LINE]
    assert transcribes == 2


@pytest.mark.asyncio
async def test_prime_speaks_fallback_when_pipecat_not_ready(lp, monkeypatch):
    spoken: list[str] = []

    async def fake_start():
        return None

    class _Client:
        ready = False

        def request_close(self):
            return None

    monkeypatch.setattr(
        "reachy_subconscious_expression_app.conversation.pipecat_client.start_for_conversation",
        fake_start,
    )
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.conversation.pipecat_client.get_client",
        lambda: _Client(),
    )
    vm.set_mode(vm.MODE_PIPECAT)
    vm.clear_session_override()
    h = _handler(lp)

    async def speak(line, *a, **k):
        spoken.append(line)

    h._stream_tts_sentence = speak
    await h._prime_voice_mode()
    assert spoken == [vm.PIPECAT_FALLBACK_LINE]
    assert h._voice_session.path == "local"
    assert h._voice_session.speak == vm.PIPECAT_FALLBACK_LINE


@pytest.mark.asyncio
async def test_local_mode_still_runs_stt(lp):
    h = _handler(lp)
    h._voice_session = vm.VoiceSession(
        mode=vm.MODE_LOCAL, path="local", speak=None, fail_closed=False,
    )
    called = []

    async def transcribe(*a, **k):
        called.append(True)
        return ""

    h._transcribe_audio = transcribe
    await h._process_turn(b"\x00\x00" * 320)
    assert called == [True]


@pytest.mark.asyncio
async def test_pump_stops_when_client_is_not_ready(lp, monkeypatch):
    takes = 0

    class _Client:
        ready = False

        async def take_remote_pcm(self, timeout=0.1):
            nonlocal takes
            takes += 1
            return None

    monkeypatch.setattr(
        "reachy_subconscious_expression_app.conversation.pipecat_client.get_client",
        lambda: _Client(),
    )
    h = _handler(lp)
    h._running = True
    h._voice_session = vm.VoiceSession(
        mode=vm.MODE_PIPECAT, path="pipecat", speak=None, fail_closed=False,
    )
    import asyncio
    await asyncio.wait_for(h._pump_pipecat_playback(), timeout=0.5)
    assert takes == 0


@pytest.mark.asyncio
async def test_pipecat_playback_drops_when_estopped(lp, monkeypatch):
    h = _handler(lp)
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.behaviours.estop_latch.is_latched",
        lambda: True,
        raising=False,
    )
    await h._queue_pipecat_playback(b"\x00\x00" * 960, 48000)
    assert h.output_queue.empty()


@pytest.mark.asyncio
async def test_barge_in_drops_pending_remote_pcm(lp):
    client = pc.get_client()
    client.push_remote_pcm(b"\x01\x00" * 960, 48000)
    h = _handler(lp)
    h._interrupt_active_turn("user interrupted")
    assert await client.take_remote_pcm(timeout=0.01) is None
