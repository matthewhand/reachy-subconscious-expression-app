"""Issue #61 — LocalPipelineHandler barge-in gating, end to end through
``_trigger_turn_processing`` (STT / LLM stubbed). Stubs the conversation-app
modules only when they are not installed, and only for these tests."""
from __future__ import annotations

import asyncio
import importlib
import sys
import types

import pytest

from reachy_subconscious_expression_app.conversation import barge_policy as bp
from reachy_subconscious_expression_app.core import barge_signal

LP = "reachy_subconscious_expression_app.conversation.local_pipeline"


def _stub_modules(monkeypatch):
    try:
        import fastrtc  # noqa: F401
        import reachy_mini_conversation_app.conversation_handler  # noqa: F401
        return
    except Exception:
        pass
    fr = types.ModuleType("fastrtc")
    fr.AdditionalOutputs = lambda *a, **k: ("out", a, k)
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
    for name, mod in (("fastrtc", fr), ("reachy_mini_conversation_app", root),
                      ("reachy_mini_conversation_app.conversation_handler", ch),
                      ("reachy_mini_conversation_app.tools", tools),
                      ("reachy_mini_conversation_app.tools.core_tools", ct)):
        monkeypatch.setitem(sys.modules, name, mod)


@pytest.fixture
def lp(monkeypatch):
    for k in list(__import__("os").environ):
        if k.startswith(("REACHY_BARGE_", "REACHY_STT_")):
            monkeypatch.delenv(k, raising=False)
    _stub_modules(monkeypatch)
    monkeypatch.delitem(sys.modules, LP, raising=False)
    mod = importlib.import_module(LP)
    yield mod
    sys.modules.pop(LP, None)


@pytest.fixture(autouse=True)
def _reset_signal():
    barge_signal.reset_for_tests()
    yield
    barge_signal.reset_for_tests()


class Clock:
    def __init__(self, t=100.0):
        self.t = t

    def __call__(self):
        return self.t


def make(lp, transcript="please stop talking now"):
    h = lp.LocalPipelineHandler(deps=None, llm_url="http://x/v1",
                                tts_url="http://y/v1/audio/speech")
    h._ambient_path = None                       # fixed fallback ambient 0.02
    h._now = Clock()
    h.stt_calls = []
    h.replies = []

    async def fake_stt(wav, gen=None, is_current=None):
        h.stt_calls.append(len(wav))
        return transcript

    async def fake_respond(text, _wrapped=False):
        h.replies.append(text)
        await asyncio.sleep(10)                  # a long reply keeps the turn busy

    h._transcribe_audio = fake_stt
    h._respond_to_transcript = fake_respond
    return h


def stats(h, level, dur=1.5, *, tts=False, start=None):
    frames = max(1, int(dur / 0.02))
    t = h._now()
    return bp.UtteranceStats(duration_s=dur, speech_frames=frames,
                             sq_sum=frames * (level * 32768.0) ** 2, tts_overlap=tts,
                             start_ts=t - dur if start is None else start, end_ts=t)


def audio(dur):
    return b"\x00\x01" * int(16000 * dur)


async def busy_turn(h):
    old = asyncio.create_task(asyncio.sleep(10))
    h._current_turn_task = old
    h._turn_transcribed = True                   # past STT: no merge
    h._turn_audio, h._turn_stats = audio(1), stats(h, 0.05, 1.0, start=0.0)
    return old


async def settle(h):
    if h._candidate_task is not None:
        await h._candidate_task
    await asyncio.sleep(0)


async def test_short_utterance_does_not_interrupt(lp):
    h = make(lp)
    old = await busy_turn(h)
    h._trigger_turn_processing(audio(0.4), stats=stats(h, 0.3, 0.4))
    await settle(h)
    assert not old.cancelled() and h.stt_calls == [] and h.replies == []
    assert barge_signal.recent_events() == 1
    old.cancel()


async def test_quiet_utterance_does_not_interrupt_or_transcribe(lp):
    h = make(lp)
    old = await busy_turn(h)
    h._trigger_turn_processing(audio(2), stats=stats(h, 0.03, 2.0))
    await settle(h)
    assert not old.cancelled() and h.stt_calls == []
    old.cancel()


async def test_real_speech_interrupts_after_transcript(lp):
    h = make(lp)
    old = await busy_turn(h)
    gen0 = barge_signal.cancel_generation()
    h._trigger_turn_processing(audio(1.5), stats=stats(h, 0.06, 1.5))
    assert not old.cancelled()                   # no cancel on VAD alone
    await settle(h)
    await asyncio.sleep(0)
    assert old.cancelled()
    assert h.stt_calls and h.replies == ["please stop talking now"]
    assert barge_signal.cancel_generation() == gen0 + 1
    h._current_turn_task.cancel()


async def test_one_word_transcript_does_not_interrupt(lp):
    h = make(lp, transcript="uh")
    old = await busy_turn(h)
    h._trigger_turn_processing(audio(1.5), stats=stats(h, 0.06, 1.5))
    await settle(h)
    assert h.stt_calls and not old.cancelled() and h.replies == []
    old.cancel()


async def test_debounce_one_interruption_per_window(lp):
    h = make(lp)
    await busy_turn(h)
    h._trigger_turn_processing(audio(1.5), stats=stats(h, 0.06, 1.5))
    await settle(h)
    first = h._current_turn_task
    assert h.replies == ["please stop talking now"]
    h._now.t += 1.0                              # inside the 2 s window
    h._trigger_turn_processing(audio(1.5), stats=stats(h, 0.06, 1.5))
    await settle(h)
    assert h.replies == ["please stop talking now"] and not first.cancelled()
    h._now.t += 1.5                              # window over
    h._trigger_turn_processing(audio(1.5), stats=stats(h, 0.06, 1.5))
    await settle(h)
    await asyncio.sleep(0)
    assert len(h.replies) == 2 and first.cancelled()
    h._current_turn_task.cancel()


async def test_tts_playing_requires_louder_speech(lp):
    h = make(lp)
    old = await busy_turn(h)
    h._tts_play_until = h._now() + 5.0           # Reachy is talking
    h._trigger_turn_processing(audio(1.5), stats=stats(h, 0.06, 1.5, tts=True))
    await settle(h)
    assert h.stt_calls == [] and not old.cancelled()
    h._trigger_turn_processing(audio(1.5), stats=stats(h, 0.12, 1.5, tts=True))
    await settle(h)
    await asyncio.sleep(0)
    assert old.cancelled() and h.replies
    h._current_turn_task.cancel()


async def test_back_to_back_utterances_merge_before_transcript(lp):
    h = make(lp)
    seen = []

    async def fake_process(a):
        seen.append(len(a))
        await asyncio.sleep(10)

    h._process_turn = fake_process
    s1 = stats(h, 0.05, 0.5)
    h._trigger_turn_processing(audio(0.5), stats=s1)       # short fragment
    await asyncio.sleep(0)
    first = h._current_turn_task
    h._now.t += 0.9
    s2 = stats(h, 0.05, 0.8, start=s1.end_ts + 0.4)         # 0.4 s gap
    h._trigger_turn_processing(audio(0.8), stats=s2)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert first.cancelled()
    assert seen == [len(audio(0.5)), len(audio(0.5)) + len(audio(0.8))]
    h._current_turn_task.cancel()


async def test_idle_quiet_skipped_and_normal_starts_turn(lp):
    h = make(lp)
    started = []

    async def fake_process(a):
        started.append(len(a))

    h._process_turn = fake_process
    h._trigger_turn_processing(audio(1.0), stats=stats(h, 0.004, 1.0))
    h._trigger_turn_processing(audio(1.0), stats=stats(h, 0.03, 1.0, start=0.0))
    await asyncio.sleep(0)
    assert started == [len(audio(1.0))]


async def test_capped_background_not_transcribed(lp):
    h = make(lp)
    started = []

    async def fake_process(a):
        started.append(len(a))

    h._process_turn = fake_process
    s = stats(h, 0.03, 30.0)
    s.capped = True
    h._trigger_turn_processing(audio(30.0), stats=s)
    await asyncio.sleep(0)
    assert started == []


async def test_vad_loop_measures_level_and_tts_overlap(lp):
    h = make(lp)
    calls = []
    h._trigger_turn_processing = lambda a, stats=None: calls.append(stats)
    h._detect_speech = lambda chunk: chunk[0:2] != b"\x00\x00"
    loud = (b"\xe8\x03" * 320)                   # int16 1000 -> level ~0.0305
    silence = b"\x00\x00" * 320
    h._tts_play_until = h._now() + 2.0
    for _ in range(40):
        h._vad_byte_buffer.extend(loud)
    for _ in range(40):
        h._vad_byte_buffer.extend(silence)
    import numpy as np
    await h.receive((16000, np.zeros(0, dtype=np.int16)))  # no-op frame
    await h.receive((16000, np.zeros(320, dtype=np.int16)))
    assert calls and calls[0].level == pytest.approx(1000 / 32768, rel=1e-3)
    assert calls[0].tts_overlap is True


async def test_legacy_switch_restores_immediate_interrupt(lp, monkeypatch):
    monkeypatch.setenv("REACHY_BARGE_ENABLED", "0")
    h = make(lp)
    started = []

    async def fake_process(a):
        started.append(len(a))

    h._process_turn = fake_process
    old = await busy_turn(h)
    h._trigger_turn_processing(audio(0.3), stats=stats(h, 0.001, 0.3))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert old.cancelled() and started


def _count_marks(lp, monkeypatch):
    marks = []
    monkeypatch.setattr(lp, "mark_conversation_activity", lambda: marks.append(1))
    return marks


async def test_background_hum_does_not_keep_the_chat_alive(lp, monkeypatch):
    """Room noise the VAD calls speech but the gate rejects (capped-background)
    must not refresh the conversation heartbeat on every frame -- it kept the
    guardian's 15 s post-chat grace fresh forever, so the robot never slept."""
    marks = _count_marks(lp, monkeypatch)
    h = make(lp)
    started = []
    h._start_audio_turn = lambda a, s=None: started.append(s)
    h._detect_speech = lambda chunk: chunk[0:2] != b"\x00\x00"
    hum = b"\xe8\x03" * 320                      # level ~0.03, below the strict gate
    import numpy as np
    for _ in range(1500):
        h._vad_byte_buffer.extend(hum)
    await h.receive((16000, np.zeros(320, dtype=np.int16)))
    assert started == []                         # gate said capped-background
    assert len(marks) == 1                       # VAD start only, not 1500 frames


async def test_accepted_utterance_marks_activity(lp, monkeypatch):
    marks = _count_marks(lp, monkeypatch)
    h = make(lp)
    started = []
    h._start_audio_turn = lambda a, s=None: started.append(s)
    h._detect_speech = lambda chunk: chunk[0:2] != b"\x00\x00"
    loud = b"\x70\x17" * 320                     # int16 6000 -> level ~0.18
    silence = b"\x00\x00" * 320
    import numpy as np
    for _ in range(40):
        h._vad_byte_buffer.extend(loud)
    for _ in range(40):
        h._vad_byte_buffer.extend(silence)
    await h.receive((16000, np.zeros(320, dtype=np.int16)))
    assert len(started) == 1
    assert len(marks) == 2                       # VAD start + accepted turn
