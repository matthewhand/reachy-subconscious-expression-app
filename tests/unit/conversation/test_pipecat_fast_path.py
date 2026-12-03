"""pipecat_fast is a real voice path: skip local STT/LLM/TTS, play remote."""

from __future__ import annotations

import asyncio

import importlib
import sys
import types

import numpy as np
import time

import pytest

from reachy_subconscious_expression_app.conversation import pipecat_client as pc
from reachy_subconscious_expression_app.conversation import voice_mode as vm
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
    monkeypatch.setenv("REACHY_VOICE_PATH_FILE", str(tmp_path / "voice-path.json"))
    us._cache["key"] = None
    us._cache["data"] = {}
    vm.clear_session_override()
    vm.clear_voice_path()
    monkeypatch.delenv(vm.FALLBACK_ENV, raising=False)
    monkeypatch.setenv("REACHY_PIPECAT_READY_TIMEOUT_S", "0.05")
    monkeypatch.setenv("REACHY_PIPECAT_START_TIMEOUT_S", "0.05")
    _stub_modules(monkeypatch)
    monkeypatch.delitem(sys.modules, LP, raising=False)
    mod = importlib.import_module(LP)
    yield mod
    sys.modules.pop(LP, None)
    vm.clear_session_override()
    vm.clear_voice_path()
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
async def test_pipecat_unavailable_does_not_run_local_or_speak(lp):
    h = _handler(lp)
    h._voice_session = vm.VoiceSession(
        mode=vm.MODE_PIPECAT,
        path=vm.PATH_PIPECAT_UNAVAILABLE,
        speak=None,
        fail_closed=True,
        log="pipecat unavailable",
    )
    spoken: list[str] = []
    called: list[str] = []

    async def speak(line, *a, **k):
        spoken.append(line)

    async def transcribe(*a, **k):
        called.append("stt")
        return "should not run"

    async def llm(*a, **k):
        called.append("llm")
        return False

    h._stream_tts_sentence = speak
    h._transcribe_audio = transcribe
    h._run_llm_and_tts = llm
    await h._process_turn(b"\x00\x00" * 320)
    assert spoken == []
    assert called == []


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


def _enable_pipecat(monkeypatch):
    monkeypatch.setenv(vm.ENABLE_ENV, "1")
    monkeypatch.setenv(vm.URL_ENV, "http://pipecat-host.lan:8186")
    monkeypatch.setenv("REACHY_PIPECAT_LAN_ONLY", "1")
    ps.set_scope("lan")


def _not_ready_client():
    class _Client:
        ready = False

        def request_close(self):
            return None

    return _Client()


@pytest.mark.asyncio
async def test_prime_fails_closed_when_pipecat_not_ready(lp, monkeypatch, caplog):
    spoken: list[str] = []

    async def fake_start():
        return None

    _enable_pipecat(monkeypatch)
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.conversation.pipecat_client.start_for_conversation",
        fake_start,
    )
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.conversation.pipecat_client.get_client",
        _not_ready_client,
    )
    vm.set_mode(vm.MODE_PIPECAT)
    vm.clear_session_override()
    h = _handler(lp)

    async def speak(line, *a, **k):
        spoken.append(line)

    h._stream_tts_sentence = speak
    with caplog.at_level("ERROR"):
        await h._prime_voice_mode()
    assert spoken == []
    assert h._voice_session.path == vm.PATH_PIPECAT_UNAVAILABLE
    assert h._voice_session.fail_closed is True
    assert h._voice_session.speak is None
    assert vm.voice_path() == vm.PATH_PIPECAT_UNAVAILABLE
    assert "unavailable" in caplog.text.lower() or "ready" in caplog.text.lower()


@pytest.mark.asyncio
async def test_prime_speaks_fallback_when_fallback_local(lp, monkeypatch):
    spoken: list[str] = []

    async def fake_start():
        return None

    monkeypatch.setenv(vm.FALLBACK_ENV, "local")
    _enable_pipecat(monkeypatch)
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.conversation.pipecat_client.start_for_conversation",
        fake_start,
    )
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.conversation.pipecat_client.get_client",
        _not_ready_client,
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
async def test_prime_waits_for_ready_then_uses_pipecat(lp, monkeypatch):
    import asyncio

    state = {"ready": False}

    async def fake_start():
        async def later():
            await asyncio.sleep(0.05)
            state["ready"] = True

        asyncio.get_running_loop().create_task(later())

    class _Client:
        @property
        def ready(self):
            return state["ready"]

        def request_close(self):
            return None

    monkeypatch.setenv("REACHY_PIPECAT_READY_TIMEOUT_S", "1")

    monkeypatch.setenv("REACHY_PIPECAT_START_TIMEOUT_S", "1")
    _enable_pipecat(monkeypatch)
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
    spoken: list[str] = []

    async def speak(line, *a, **k):
        spoken.append(line)

    h._stream_tts_sentence = speak
    await h._prime_voice_mode()
    assert spoken == []
    assert h._voice_session.path == "pipecat"
    assert vm.voice_path() == "pipecat"


@pytest.mark.asyncio
async def test_later_ready_client_is_used_on_next_prime(lp, monkeypatch):
    state = {"ready": False}

    async def fake_start():
        return None

    class _Client:
        @property
        def ready(self):
            return state["ready"]

        def request_close(self):
            return None

    _enable_pipecat(monkeypatch)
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
    await h._prime_voice_mode()
    assert h._voice_session.path == vm.PATH_PIPECAT_UNAVAILABLE
    state["ready"] = True
    await h._prime_voice_mode()
    assert h._voice_session.path == "pipecat"
    assert vm.voice_path() == "pipecat"


@pytest.mark.asyncio
async def test_prime_does_not_speak_fallback_while_asleep(lp, monkeypatch):
    spoken: list[str] = []

    async def fake_start():
        return None

    monkeypatch.setenv(vm.FALLBACK_ENV, "local")
    _enable_pipecat(monkeypatch)
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.conversation.pipecat_client.start_for_conversation",
        fake_start,
    )
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.conversation.pipecat_client.get_client",
        _not_ready_client,
    )
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.core.live_contracts.read_guardian_state",
        lambda *a, **k: {"state": "SLEEPING"},
        raising=False,
    )
    vm.set_mode(vm.MODE_PIPECAT)
    vm.clear_session_override()
    h = _handler(lp)

    async def speak(line, *a, **k):
        spoken.append(line)

    h._stream_tts_sentence = speak
    await h._prime_voice_mode()
    assert spoken == []
    assert h._voice_session.path == "local"


@pytest.mark.asyncio
async def test_prime_does_not_speak_fallback_during_quiet_hours(lp, monkeypatch):
    spoken: list[str] = []

    async def fake_start():
        return None

    monkeypatch.setenv(vm.FALLBACK_ENV, "local")
    _enable_pipecat(monkeypatch)
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.conversation.pipecat_client.start_for_conversation",
        fake_start,
    )
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.conversation.pipecat_client.get_client",
        _not_ready_client,
    )
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.audio.night_volume.status",
        lambda *a, **k: {"phase": "night"},
        raising=False,
    )
    vm.set_mode(vm.MODE_PIPECAT)
    vm.clear_session_override()
    h = _handler(lp)

    async def speak(line, *a, **k):
        spoken.append(line)

    h._stream_tts_sentence = speak
    await h._prime_voice_mode()
    assert spoken == []


@pytest.mark.asyncio
async def test_stream_tts_is_silent_while_asleep(lp, monkeypatch):
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.core.live_contracts.read_guardian_state",
        lambda *a, **k: {"state": "SLEEPING"},
        raising=False,
    )
    h = _handler(lp)
    queued = []

    async def boom(*a, **k):
        queued.append(True)
        raise AssertionError("TTS must not run while SLEEPING")

    h._stream_tts_to = boom
    h._stream_tts_onboard = boom
    await h._stream_tts_sentence("hello there")
    assert queued == []
    assert h.output_queue.empty()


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


@pytest.mark.asyncio
async def test_start_audio_turn_skips_think_cue_when_fail_closed(lp, monkeypatch):
    from reachy_subconscious_expression_app.expression import think_cue as tc

    started = []
    monkeypatch.setattr(tc, "start", lambda *a, **k: started.append(k) or True)
    h = _handler(lp)
    h._voice_session = vm.VoiceSession(
        mode=vm.MODE_PIPECAT, path=vm.PATH_PIPECAT_UNAVAILABLE,
        speak=None, fail_closed=True,
    )
    h._start_audio_turn(b"\x00\x00" * 320, None)
    await h._current_turn_task
    assert started == []
    assert tc.is_active() is False


@pytest.mark.asyncio
async def test_pipecat_think_cue_is_head_only_and_ends_on_first_audio(lp, monkeypatch):
    from reachy_subconscious_expression_app.expression import think_cue as tc

    tc.reset_for_tests()
    monkeypatch.setattr(tc, "motion_allowed", lambda: True)
    monkeypatch.setattr(tc, "resolved_mode", lambda scope=None: "motion+sound")
    h = _handler(lp)
    h._voice_session = vm.VoiceSession(
        mode=vm.MODE_PIPECAT, path="pipecat", speak=None, fail_closed=False,
    )
    h._start_audio_turn(b"\x00\x00" * 320, None)
    assert tc.is_active() is True
    assert tc.want_sound() is False
    task = getattr(h, "_think_filler_task", None)
    assert task is None or task.done()
    await h._queue_pipecat_playback(b"\x00\x00" * 960, 48000)
    assert tc.is_active() is False
    if h._current_turn_task is not None:
        await h._current_turn_task


@pytest.mark.asyncio
async def test_pump_marks_unavailable_when_connection_drops(lp, monkeypatch):
    class _Client:
        ready = True

        async def take_remote_pcm(self, timeout=0.1):
            self.ready = False
            return None

    client = _Client()
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.conversation.pipecat_client.get_client",
        lambda: client,
    )
    h = _handler(lp)
    h._running = True
    h._voice_session = vm.VoiceSession(
        mode=vm.MODE_PIPECAT, path="pipecat", speak=None, fail_closed=False,
    )
    import asyncio
    await asyncio.wait_for(h._pump_pipecat_playback(), timeout=1.0)
    assert h._voice_session.path == vm.PATH_PIPECAT_UNAVAILABLE
    assert h._voice_session.fail_closed is True
    assert vm.voice_path() == vm.PATH_PIPECAT_UNAVAILABLE
    from reachy_subconscious_expression_app.core import live_contracts as lc
    assert lc.published_voice_path() == vm.PATH_PIPECAT_UNAVAILABLE
    req = lc.guardian_request_file().read_text()
    assert req.split(":", 1)[0].strip() == lc.VERB_SLEEP
    assert h._voice_session.path != "local"


@pytest.mark.asyncio
async def test_pump_does_not_reconnect_or_sleep_after_local_close(lp, monkeypatch):
    """A close we initiated (boot probe / hang-up) is not a drop."""
    class _Client:
        ready = False
        _closed = True
        state = "closed"
        reconnects = 0

        async def take_remote_pcm(self, timeout=0.1):
            return None

        async def reconnect_after_drop(self):
            self.reconnects += 1
            return False

        async def wait_until_ready(self, timeout=None):
            return False

    client = _Client()
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.conversation.pipecat_client.get_client",
        lambda: client,
    )
    h = _handler(lp)
    h._running = True
    h._voice_session = vm.VoiceSession(
        mode=vm.MODE_PIPECAT, path="pipecat", speak=None, fail_closed=False,
    )
    import asyncio
    await asyncio.wait_for(h._pump_pipecat_playback(), timeout=0.5)
    assert client.reconnects == 0
    assert h._voice_session.path == "pipecat"
    from reachy_subconscious_expression_app.core import live_contracts as lc
    req = lc.guardian_request_file()
    assert (not req.exists()) or lc.VERB_SLEEP not in req.read_text()


@pytest.mark.asyncio
async def test_pump_reconnects_after_drop_without_leaving_pipecat(lp, monkeypatch):
    import asyncio

    class _Client:
        def __init__(self):
            self.ready = True
            self.n = 0
            self.reconnects = 0

        async def take_remote_pcm(self, timeout=0.1):
            self.n += 1
            if self.n == 1:
                self.ready = False
                return None
            if self.n == 2:
                return (48000, b"\x00\x10" * 960)  # audible (silence is gated)
            await asyncio.sleep(timeout)
            return None

        async def reconnect_after_drop(self):
            self.reconnects += 1
            self.ready = True
            return True

    client = _Client()
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.conversation.pipecat_client.get_client",
        lambda: client,
    )
    h = _handler(lp)
    h._running = True
    h._voice_session = vm.VoiceSession(
        mode=vm.MODE_PIPECAT, path="pipecat", speak=None, fail_closed=False,
    )

    async def stop_soon():
        await asyncio.sleep(0.15)
        h._running = False

    asyncio.get_running_loop().create_task(stop_soon())
    await asyncio.wait_for(h._pump_pipecat_playback(), timeout=1.0)
    assert client.reconnects == 1
    assert h._voice_session.path == "pipecat"
    assert not h.output_queue.empty()


@pytest.mark.asyncio
async def test_pump_sleeps_after_repeated_drops_in_one_chat(lp, monkeypatch):
    """Each reconnect succeeds but the session keeps dying: sleep, not loop.

    MAX_DROPS_PER_CHAT=3 means at most 3 reconnects; the 4th drop sleeps
    without another reconnect attempt.
    """
    class _Client:
        ready = True
        _closed = False
        reconnects = 0

        async def take_remote_pcm(self, timeout=0.1):
            self.ready = False
            return None

        async def reconnect_after_drop(self):
            self.reconnects += 1
            self.ready = True
            return True

    client = _Client()
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.conversation.pipecat_client.get_client",
        lambda: client,
    )
    monkeypatch.setenv("REACHY_PIPECAT_MAX_DROPS_PER_CHAT", "3")
    h = _handler(lp)
    h._running = True
    h._voice_session = vm.VoiceSession(
        mode=vm.MODE_PIPECAT, path="pipecat", speak=None, fail_closed=False,
    )
    import asyncio
    await asyncio.wait_for(h._pump_pipecat_playback(), timeout=2.0)
    assert client.reconnects == 3
    assert h._voice_session.path == vm.PATH_PIPECAT_UNAVAILABLE
    from reachy_subconscious_expression_app.core import live_contracts as lc
    req = lc.guardian_request_file().read_text()
    assert req.split(":", 1)[0].strip() == lc.VERB_SLEEP


@pytest.mark.asyncio
async def test_pump_resumes_when_client_reconnects(lp, monkeypatch):
    import asyncio

    class _Client:
        def __init__(self):
            self.ready = True
            self.n = 0

        async def take_remote_pcm(self, timeout=0.1):
            self.n += 1
            if self.n == 1:
                self.ready = False

                async def later():
                    await asyncio.sleep(0.02)
                    self.ready = True

                asyncio.get_running_loop().create_task(later())
                return None
            if self.n == 2:
                return (48000, b"\x00\x10" * 960)  # audible (silence is gated)
            await asyncio.sleep(timeout)
            return None

    client = _Client()
    monkeypatch.setenv("REACHY_PIPECAT_READY_TIMEOUT_S", "0.5")
    monkeypatch.setenv("REACHY_PIPECAT_START_TIMEOUT_S", "0.5")
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.conversation.pipecat_client.get_client",
        lambda: client,
    )
    h = _handler(lp)
    h._running = True
    h._voice_session = vm.VoiceSession(
        mode=vm.MODE_PIPECAT, path="pipecat", speak=None, fail_closed=False,
    )

    async def stop_soon():
        await asyncio.sleep(0.15)
        h._running = False

    asyncio.get_running_loop().create_task(stop_soon())
    await asyncio.wait_for(h._pump_pipecat_playback(), timeout=1.0)
    assert h._voice_session.path == "pipecat"
    assert not h.output_queue.empty()


@pytest.mark.asyncio
async def test_diarize_unavailable_line_silent_during_quiet_hours(lp, monkeypatch):
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.audio.night_volume.status",
        lambda *a, **k: {"phase": "night"},
        raising=False,
    )
    h = _handler(lp)
    h._voice_session = vm.VoiceSession(
        mode=vm.MODE_DIARIZE,
        path="blocked",
        speak=vm.DIARIZE_UNAVAILABLE_LINE,
        fail_closed=True,
        diarizer="moss",
    )
    spoken: list[str] = []

    async def speak(line, *a, **k):
        spoken.append(line)

    h._stream_tts_sentence = speak
    await h._process_turn(b"\x00\x00" * 320)
    assert spoken == []


@pytest.mark.asyncio
async def test_voice_path_refresh_keeps_90s_session_visible(lp, monkeypatch):
    """A conversation longer than the 60 s stale window must stay 'pipecat'."""
    import time as _time

    from reachy_subconscious_expression_app.core import live_contracts as lc

    clock = {"t": 0.0}
    monkeypatch.setattr(_time, "monotonic", lambda: clock["t"])
    h = _handler(lp)
    h._running = True
    h._voice_session = vm.VoiceSession(
        mode=vm.MODE_PIPECAT, path="pipecat", speak=None, fail_closed=False,
    )
    vm.record_voice_path("pipecat", reason="ready")
    lc.write_voice_path(
        "pipecat", reason="ready", updated_at=_time.time() - 90,
    )
    assert lc.published_voice_path(stale_s=60) == "pipecat"

    class _Client:
        ready = True

        async def take_remote_pcm(self, timeout=0.1):
            clock["t"] += 20.0
            if clock["t"] >= 90.0:
                h._running = False
            return None

    monkeypatch.setattr(
        "reachy_subconscious_expression_app.conversation.pipecat_client.get_client",
        lambda: _Client(),
    )
    import asyncio
    await asyncio.wait_for(h._pump_pipecat_playback(), timeout=1.0)
    snap = lc.read_voice_path(stale_s=60)
    assert snap["voice_path"] == "pipecat"
    assert float(snap["updated_at"]) > _time.time() - 5
    assert lc.published_voice_path(stale_s=60) == "pipecat"


@pytest.mark.asyncio
async def test_local_turn_refreshes_voice_path(lp, monkeypatch):
    import time as _time

    from reachy_subconscious_expression_app.core import live_contracts as lc

    clock = {"t": 0.0}
    monkeypatch.setattr(_time, "monotonic", lambda: clock["t"])
    h = _handler(lp)
    h._voice_session = vm.VoiceSession(
        mode=vm.MODE_LOCAL, path="local", speak=None, fail_closed=False,
    )
    vm.record_voice_path("local")
    lc.write_voice_path("local", reason="default", updated_at=_time.time() - 90)

    async def skip_stt(*a, **k):
        return ""

    h._transcribe_audio = skip_stt
    clock["t"] = 25.0
    await h._process_turn(b"\x00\x00" * 320)
    snap = lc.read_voice_path(stale_s=60)
    assert snap["voice_path"] == "local"
    assert float(snap["updated_at"]) > _time.time() - 5


@pytest.mark.asyncio
async def test_pipecat_reply_audio_is_metered_received_queued_and_skipped(lp, monkeypatch):
    from reachy_subconscious_expression_app.conversation import reply_audio_meter as ram

    meter = ram.ReplyAudioMeter(gap_s=0.6)
    monkeypatch.setattr(ram, "METER", meter)
    h = _handler(lp)
    h._voice_session = vm.VoiceSession(
        mode=vm.MODE_PIPECAT, path="pipecat", speak=None, fail_closed=False,
    )
    pcm = b"\x00\x00" * 960
    meter.received(960, 48000)
    await h._queue_pipecat_playback(pcm, 48000, gen=h._turn_gen)
    assert meter._q.frames == 1
    await h._queue_pipecat_playback(pcm, 48000, gen=h._turn_gen + 1)
    assert meter._skip_reasons == {"stale_gen": 1}


@pytest.mark.asyncio
async def test_pump_meters_received_pcm(lp, monkeypatch):
    import asyncio

    from reachy_subconscious_expression_app.conversation import reply_audio_meter as ram

    meter = ram.ReplyAudioMeter(gap_s=0.6)
    monkeypatch.setattr(ram, "METER", meter)
    h = _handler(lp)
    h._running = True
    h._voice_session = vm.VoiceSession(
        mode=vm.MODE_PIPECAT, path="pipecat", speak=None, fail_closed=False,
    )
    items = [(48000, b"\x00\x10" * 960)]  # audible (silence is gated)

    class _C:
        ready = True

        async def take_remote_pcm(self, timeout=0.1):
            if items:
                return items.pop()
            h._running = False
            return None

    monkeypatch.setattr(pc, "get_client", lambda: _C())
    await asyncio.wait_for(h._pump_pipecat_playback(), timeout=1.0)
    assert meter._rx.frames == 1
    assert meter._q.frames == 1


@pytest.mark.asyncio
async def test_pipecat_playback_checks_safety_gates_once_per_quarter_second(lp, monkeypatch):
    """Reply frames arrive every 20 ms; the estop/sleep/state files are read
    at most every 0.25 s, not per frame (GIL convoy on the conv loop)."""
    h = _handler(lp)
    checks = []
    monkeypatch.setattr(h, "_playback_allowed", lambda: checks.append(1) or True)
    for _ in range(10):
        await h._queue_pipecat_playback(b"\x00\x00" * 960, 48000)
    assert len(checks) == 1
    assert h.output_queue.qsize() == 10


def _voiced(n=960):
    return (np.arange(n, dtype=np.int16) % 180 * 50).astype(np.int16).tobytes()


def test_pipecat_idle_silence_is_not_reply_audio(lp):
    """The Pipecat track streams digital silence at 50 fps between replies.
    Silence after a short trailing window must not be played, counted as a
    reply, or keep the chat 'speaking' (it blocked the nap and kept the loop
    busy resampling zeros)."""
    h = _handler(lp)
    silent = b"\x00\x00" * 960
    assert h._admit_pipecat_frame(silent, now=10.0) is False  # nothing voiced yet
    assert h._admit_pipecat_frame(_voiced(), now=11.0) is True
    assert h._admit_pipecat_frame(silent, now=11.3) is True   # pause inside a reply
    assert h._admit_pipecat_frame(silent, now=11.7) is False  # past the 0.6 s tail
    assert h._admit_pipecat_frame(_voiced(), now=20.0) is True


def test_near_silent_opus_noise_counts_as_silence(lp):
    h = _handler(lp)
    tiny = (np.array([0, 1, -2, 3, -1] * 192, dtype=np.int16)).tobytes()
    assert h._admit_pipecat_frame(tiny, now=1.0) is False


@pytest.mark.asyncio
async def test_pump_ignores_a_silent_stream_and_closes_the_reply(lp, monkeypatch):
    from reachy_subconscious_expression_app.conversation import reply_audio_meter as ram

    frames = [(48000, _voiced())] + [(48000, b"\x00\x00" * 960)] * 200
    h = _handler(lp)

    class _Client:
        ready = True
        _closed = False

        async def take_remote_pcm(self, timeout=0.1):
            if frames:
                return frames.pop(0)
            h._running = False
            return None

    meter = ram.ReplyAudioMeter()  # production gap
    monkeypatch.setattr(ram, "METER", meter)
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.conversation.pipecat_client.get_client",
        lambda: _Client(),
    )
    h._running = True
    h._voice_session = vm.VoiceSession(
        mode=vm.MODE_PIPECAT, path="pipecat", speak=None, fail_closed=False,
    )
    import asyncio
    await asyncio.wait_for(h._pump_pipecat_playback(), timeout=2.0)
    # Only the audible frame is metered as reply audio; silence never
    # opens or extends the reply. #221: the pump stopping closes it.
    assert meter._rx.frames == 1
    assert meter._open is False
    # The tail itself (deterministic clock): 0.6 s of silence, then nothing.
    h2 = _handler(lp)
    h2._admit_pipecat_frame(_voiced(), now=0.0)
    queued = sum(h2._admit_pipecat_frame(b"\x00\x00" * 960, now=0.02 * i) for i in range(1, 200))
    assert queued == 29  # 0.02..0.58 s inside the tail, nothing after


def _fake_pipecat_startup(monkeypatch):
    """Fake transport controls: no sockets, no services, no hardware."""
    started = []

    async def fake_start():
        started.append(True)

    class FakeTransport:
        ready = True

        async def take_remote_pcm(self, timeout=0.1):
            return None

        async def reconnect_after_drop(self):
            return False

        async def wait_until_ready(self, timeout=None):
            return True

        def request_close(self):
            return None

        async def close(self):
            return None

    monkeypatch.setattr(
        "reachy_subconscious_expression_app.conversation.pipecat_client.start_for_conversation",
        fake_start,
    )
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.conversation.pipecat_client.get_client",
        lambda: FakeTransport(),
    )
    return started


@pytest.mark.asyncio
async def test_saved_wake_startup_explicit_pipecat(lp, monkeypatch):
    """Saved wake backend wins at start_up; default mode is local, legacy map empty."""
    from reachy_subconscious_expression_app.core import voice_profile as vp
    from reachy_subconscious_expression_app.wakewords import pipeline_map as pm

    monkeypatch.delenv(pm.WAKEWORD_VOICE_MODES_ENV, raising=False)
    us.set_value(vm.SETTING_KEY, vm.MODE_LOCAL)
    _enable_pipecat(monkeypatch)
    vp.clear_options_cache()
    vp._store_cache = None
    vp.save_profile("wake", "okay_nabu", vp.VoiceProfile(pipeline="pipecat"))

    started = _fake_pipecat_startup(monkeypatch)
    h = _handler(lp)
    await asyncio.wait_for(h.start_up(), timeout=10)
    try:
        assert started == [True]
        assert h._voice_session.path == "pipecat"
        # Runtime egress label reflects the chosen path, not the default (#282).
        assert vm.voice_path() == "pipecat"
    finally:
        await h.shutdown()


@pytest.mark.asyncio
async def test_saved_wake_startup_inherited_pipecat_is_ignored(lp, monkeypatch):
    """Default/env inheritance must not stand in for an explicit saved wake choice."""
    from reachy_subconscious_expression_app.core import voice_profile as vp
    from reachy_subconscious_expression_app.wakewords import pipeline_map as pm

    monkeypatch.delenv(pm.WAKEWORD_VOICE_MODES_ENV, raising=False)
    us.set_value(vm.SETTING_KEY, vm.MODE_LOCAL)
    _enable_pipecat(monkeypatch)
    monkeypatch.setenv("REACHY_PIPELINE", "pipecat")
    vp.clear_options_cache()
    vp._store_cache = None
    vp.save_profile("default", "", vp.VoiceProfile(pipeline="pipecat"))

    started = _fake_pipecat_startup(monkeypatch)
    h = _handler(lp)
    await asyncio.wait_for(h.start_up(), timeout=10)
    try:
        assert started == []
        assert h._voice_session.path == "local"
    finally:
        await h.shutdown()


@pytest.mark.asyncio
async def test_saved_wake_startup_denied_scope_fails_closed(lp, monkeypatch):
    """Explicit saved Pipecat selection reuses the existing unavailable/fail-closed policy."""
    from reachy_subconscious_expression_app.core import voice_profile as vp
    from reachy_subconscious_expression_app.wakewords import pipeline_map as pm

    monkeypatch.delenv(pm.WAKEWORD_VOICE_MODES_ENV, raising=False)
    us.set_value(vm.SETTING_KEY, vm.MODE_LOCAL)
    monkeypatch.setenv(vm.ENABLE_ENV, "1")
    monkeypatch.setenv(vm.URL_ENV, "http://pipecat-host.lan:8186")
    monkeypatch.delenv("REACHY_PIPECAT_LAN_ONLY", raising=False)
    monkeypatch.delenv("REACHY_PIPECAT_ALLOW_CLOUD", raising=False)
    ps.set_scope("lan")
    vp.clear_options_cache()
    vp._store_cache = None
    vp.save_profile("wake", "okay_nabu", vp.VoiceProfile(pipeline="pipecat"))

    started = _fake_pipecat_startup(monkeypatch)
    h = _handler(lp)
    await asyncio.wait_for(h.start_up(), timeout=10)
    try:
        assert started == []
        assert h._voice_session.mode == vm.MODE_PIPECAT
        assert h._voice_session.path == vm.PATH_PIPECAT_UNAVAILABLE
        assert h._voice_session.fail_closed is True
    finally:
        await h.shutdown()


@pytest.mark.asyncio
async def test_auto_never_tees_voice_to_another_backend(lp, monkeypatch):
    from unittest.mock import AsyncMock, Mock
    from reachy_subconscious_expression_app.conversation import live_diarize, pipecat_client

    h = _handler(lp)
    async def prime():
        h._voice_session = vm.VoiceSession(mode=vm.MODE_AUTO, path="pipecat", speak=None,
                                           fail_closed=False)
    monkeypatch.setattr(h, "_prime_voice_mode", prime)
    monkeypatch.setattr(h, "_ensure_http_client", lambda: None)
    start_sidecar = AsyncMock()
    feed_sidecar = Mock()
    feed_pipecat = Mock()
    monkeypatch.setattr(live_diarize, "start_for_conversation", start_sidecar)
    monkeypatch.setattr(live_diarize, "feed", feed_sidecar)
    monkeypatch.setattr(pipecat_client, "feed", feed_pipecat)
    local_stt = Mock()
    monkeypatch.setattr(h, "_start_audio_turn", local_stt)
    await h.start_up()
    await h.receive((16000, np.zeros(320, dtype=np.int16)))
    h._trigger_turn_processing(b"\x00\x00" * 320)
    feed_pipecat.assert_called_once()
    feed_sidecar.assert_not_called()
    start_sidecar.assert_not_awaited()
    local_stt.assert_not_called()
