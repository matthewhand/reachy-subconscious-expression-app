"""Local pipeline hooks the thinking cue on accepted transcripts only."""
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

import numpy as np
import pytest

from reachy_subconscious_expression_app.core import live_contracts as lc
from reachy_subconscious_expression_app.core import processing_scope as ps
from reachy_subconscious_expression_app.core import user_settings as us
from reachy_subconscious_expression_app.expression import think_cue as tc
from reachy_subconscious_expression_app.subconscious import motor_state as ms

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
def lp(monkeypatch, tmp_path):
    _stub_modules(monkeypatch)
    monkeypatch.delitem(sys.modules, LP, raising=False)
    monkeypatch.setenv("REACHY_GUARDIAN_STATE_FILE", str(tmp_path / "guardian.json"))
    monkeypatch.setenv("REACHY_MOTOR_STATE_FILE", str(tmp_path / "motor-state.json"))
    monkeypatch.setenv("REACHY_NIGHT_VOLUME_ENABLED", "0")
    monkeypatch.setenv("CONVERSATION_BACKEND", "local")
    monkeypatch.setenv("REACHY_DESIRES_PATH", str(tmp_path / "desires.jsonl"))
    monkeypatch.setenv("LOCAL_STT_MODE", "auto")
    us._cache["key"] = None
    us._cache["data"] = {}
    ps.set_scope("lan")
    tc.reset_for_tests()
    lc.write_guardian_state("LISTENING", statue=False)
    ms.write_state({"motors_at_rest": False})
    mod = importlib.import_module(LP)
    yield mod
    tc.reset_for_tests()
    sys.modules.pop(LP, None)


def _pcm_wav_24k(n_samples: int = 480) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(24000)
        pcm = (np.sin(np.linspace(0, 1, n_samples)) * 5000).astype(np.int16)
        wf.writeframes(pcm.tobytes())
    return buf.getvalue()


def _pcm_16k(seconds=1.0) -> bytes:
    t = np.linspace(0, 40, int(16000 * seconds), endpoint=False)
    return (np.sin(2 * np.pi * t) * 8000).astype(np.int16).tobytes()


def _handler(lp, remote_text="please tell me a story"):
    h = lp.LocalPipelineHandler(
        deps=None, llm_url="http://llm.test/v1",
        tts_url="http://tts.test/v1/audio/speech",
        stt_url="http://stt.test/v1/audio/transcriptions",
        stt_fallback_url="http://stt-fb.test/v1/audio/transcriptions",
    )
    h._transcribe_remote = AsyncMock(return_value=remote_text)
    return h


def _wire_fast_llm(h, wav_bytes):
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


@pytest.mark.asyncio
async def test_accepted_transcript_starts_cue(lp, caplog):
    h = _handler(lp, remote_text="what is the weather")
    started = []
    orig = tc.start

    def wrap(*a, **k):
        started.append(True)
        return orig(*a, **k)

    import reachy_subconscious_expression_app.expression.think_cue as cue
    # Patch through the pipeline's imported name after handler import.
    caplog.set_level(logging.INFO)
    _wire_fast_llm(h, _pcm_wav_24k())
    # Intercept start via module function used by the pipeline.
    from reachy_subconscious_expression_app.expression import think_cue as cue_mod
    monkey_started = []
    real = cue_mod.start

    def _start(*a, **k):
        monkey_started.append(True)
        return real(*a, **k)

    cue_mod.start = _start
    try:
        await h._process_turn(_pcm_16k())
    finally:
        cue_mod.start = real
    assert monkey_started
    joined = "\n".join(r.getMessage() for r in caplog.records)
    assert "stage=cue_start" in joined


@pytest.mark.asyncio
async def test_noise_or_filler_transcript_eases_cue_home(lp, monkeypatch):
    """End-of-speech may start the cue; STT noise-reject must ease home (#180)."""
    h = _handler(lp, remote_text="hmm")
    queued = []
    tc.set_enqueue(queued.append)
    tc.start(h._begin_turn_latency())
    assert tc.is_active() is True
    await h._process_turn(_pcm_16k())
    assert tc.is_active() is False
    assert tc.pending_head_target() is None or tc.pending_head_target().phase == "leave"


@pytest.mark.asyncio
async def test_interrupt_stops_cue(lp):
    h = _handler(lp)
    tc.start(h._begin_turn_latency())
    assert tc.is_active()
    h._interrupt_active_turn("barge-in")
    assert tc.is_active() is False


@pytest.mark.asyncio
async def test_first_audio_stops_cue(lp):
    h = _handler(lp)
    lat = h._begin_turn_latency()
    tc.start(lat)
    assert tc.is_active()
    h._note_tts_queued(480, 24000)
    assert tc.is_active() is False


@pytest.mark.asyncio
async def test_filler_playback_does_not_block_event_loop(lp, monkeypatch):
    """PR #169 review: play_blocking must run off the asyncio loop."""
    import time as _time

    h = _handler(lp)
    monkeypatch.setenv("REACHY_THINK_FILLER_MS", "0")
    tc.start(h._begin_turn_latency())
    monkeypatch.setattr(tc, "_cached_filler_wav", lambda phrase: "/tmp/x.wav")

    def _slow_play(path):
        _time.sleep(0.4)
        return True

    monkeypatch.setattr(tc, "_play_cached_wav", _slow_play)
    ticks: list[float] = []

    async def _ticker():
        for _ in range(8):
            ticks.append(_time.monotonic())
            await asyncio.sleep(0.05)

    await asyncio.gather(h._think_filler_watch(h._turn_gen), _ticker())
    gaps = [b - a for a, b in zip(ticks, ticks[1:])]
    assert max(gaps) < 0.25, gaps


@pytest.mark.asyncio
async def test_first_reply_cuts_in_flight_filler(lp):
    h = _handler(lp)
    killed = []

    class _H:
        def kill(self):
            killed.append(True)

        def wait(self, timeout=None):
            return 0

        def poll(self):
            return 0

    tc.start(h._begin_turn_latency())
    tc._filler_handle = _H()
    tc._filler_started_at = tc._clock()
    tc._filler_duration_s = 2.0

    async def noop(*a, **k):
        return None

    h._stream_tts_to = noop
    h._stream_tts_onboard = noop
    await h._stream_tts_sentence("hello there friend")
    assert killed == [True]


@pytest.mark.asyncio
async def test_second_arm_does_not_restart_filler_timer(lp):
    h = _handler(lp)
    h._begin_turn_latency()
    us.set_value("think_cue_lan", "motion+sound")
    h._arm_think_cue()
    first = h._think_filler_task
    assert first is not None
    h._arm_think_cue()
    assert h._think_filler_task is first
    assert not first.cancelled()
    first.cancel()
    try:
        await first
    except (asyncio.CancelledError, Exception):
        pass


def test_reset_for_tests_restores_clock():
    tc._clock = lambda: 123.0
    tc.reset_for_tests()
    import time as _time
    assert tc._clock is _time.monotonic
