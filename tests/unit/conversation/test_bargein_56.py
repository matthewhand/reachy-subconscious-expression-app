"""Issue #56 (C7/C8): barge-in, STT concurrency and CPU budget in the local
pipeline.

Reproduces the defect-hunt experiment. Before the fix, cancelling a turn
mid-LLM-stream still left TTS audio queued after cancel + drain, because the
turn's ``finally`` awaited its TTS task to completion. Cancelled STT turns
also kept transcribing concurrently in worker threads.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

pytest.importorskip("fastrtc")

from reachy_subconscious_expression_app.conversation import local_pipeline as lp
from reachy_subconscious_expression_app.conversation import onboard_stt
from reachy_subconscious_expression_app.core import cpu_budget

_WAV_HDR = (b"RIFF\x00\x00\x00\x00WAVEfmt " + b"\x10\x00\x00\x00\x01\x00\x01\x00"
            + (24000).to_bytes(4, "little") + b"\x00" * 6 + b"\x10\x00"
            + b"data\x00\x00\x00\x00")


class _Resp:
    status_code = 200
    headers = {"content-type": "audio/wav"}

    def __init__(self, kind):
        self.kind = kind

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def aiter_lines(self):
        for s in ["One sentence here.", " Two sentence here.",
                  " Three sentence here.", " Four sentence here."]:
            yield "data: " + json.dumps({"choices": [{"delta": {"content": s}}]})
            await asyncio.sleep(0.05)
        yield "data: [DONE]"

    async def aiter_bytes(self):
        await asyncio.sleep(0.06)        # slow synth
        yield _WAV_HDR + b"\x01\x00" * 240
        await asyncio.sleep(0.06)
        yield b"\x01\x00" * 240


class _Client:
    is_closed = False

    def stream(self, method, url, **k):
        return _Resp("llm" if "chat" in url else "tts")


def _audio_items(q):
    n = 0
    while not q.empty():
        if isinstance(q.get_nowait(), tuple):
            n += 1
    return n


@pytest.fixture(autouse=True)
def _reset_budget():
    cpu_budget._reset_for_tests()
    yield
    cpu_budget._reset_for_tests()


@pytest.mark.asyncio
async def test_bargein_leaves_no_stale_audio():
    h = lp.LocalPipelineHandler(deps=None, llm_url="http://x/v1",
                                tts_url="http://y/v1/audio/speech")
    h._http_client = _Client()
    h._current_turn_task = asyncio.create_task(h._run_llm_and_tts("hi"))
    await asyncio.sleep(0.15)                       # first audio is flowing
    h._interrupt_active_turn("test barge-in")
    await asyncio.sleep(0.6)                        # old TTS would finish here
    assert _audio_items(h.output_queue) == 0
    assert h._current_turn_task.done()


@pytest.mark.asyncio
async def test_uninterrupted_turn_still_speaks_everything():
    h = lp.LocalPipelineHandler(deps=None, llm_url="http://x/v1",
                                tts_url="http://y/v1/audio/speech")
    h._http_client = _Client()
    await h._run_llm_and_tts("hi")
    assert _audio_items(h.output_queue) >= 4


@pytest.mark.asyncio
async def test_inject_text_interrupt_keeps_the_new_user_text():
    h = lp.LocalPipelineHandler(deps=None, llm_url="http://x/v1",
                                tts_url="http://y/v1/audio/speech")
    h._http_client = _Client()
    h._current_turn_task = asyncio.create_task(h._run_llm_and_tts("first"))
    await asyncio.sleep(0.12)
    await h.inject_text("user", "second")
    first = h.output_queue.get_nowait()
    assert isinstance(first, lp.AdditionalOutputs)
    h._current_turn_task.cancel()


class _SlowModel:
    def __init__(self):
        self.active = 0
        self.peak = 0
        self.calls = 0
        self._lk = threading.Lock()

    def transcribe(self, audio, **k):
        with self._lk:
            self.active += 1
            self.calls += 1
            self.peak = max(self.peak, self.active)
        time.sleep(0.2)
        with self._lk:
            self.active -= 1
        return ([SimpleNamespace(text="hello")], None)


def test_onboard_transcriptions_are_serialised():
    model = _SlowModel()
    w = onboard_stt.OnboardWhisper("tiny.en", loader=lambda *a: model)
    pcm = np.zeros(1600, dtype=np.int16).tobytes()
    ts = [threading.Thread(target=w.transcribe_pcm16, args=(pcm,)) for _ in range(3)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert model.calls == 3 and model.peak == 1


def test_superseded_utterance_is_skipped():
    model = _SlowModel()
    w = onboard_stt.OnboardWhisper("tiny.en", loader=lambda *a: model)
    pcm = np.zeros(1600, dtype=np.int16).tobytes()
    assert w.transcribe_pcm16(pcm, is_current=lambda: False) == ""
    assert model.calls == 0
    assert w.transcribe_pcm16(pcm, is_current=lambda: True) == "hello"


def test_stt_marks_cpu_busy_while_inferring():
    seen = []

    class _M:
        def transcribe(self, audio, **k):
            seen.append(cpu_budget.busy(grace_s=0) and "stt" in cpu_budget.active_kinds())
            return ([SimpleNamespace(text="x")], None)

    w = onboard_stt.OnboardWhisper("tiny.en", loader=lambda *a: _M())
    w.transcribe_pcm16(np.zeros(160, dtype=np.int16).tobytes())
    assert seen == [True]
    assert not cpu_budget.active_kinds()


def test_failed_load_retries_after_backoff(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(onboard_stt.time, "monotonic", lambda: clock[0])
    calls = []

    def _loader(*a):
        calls.append(a)
        if len(calls) == 1:
            raise OSError("transient")
        return SimpleNamespace(transcribe=lambda audio, **k: ([SimpleNamespace(text="ok")], None))

    w = onboard_stt.OnboardWhisper("tiny.en", loader=_loader)
    pcm = np.zeros(160, dtype=np.int16).tobytes()
    assert w.transcribe_pcm16(pcm) is None
    assert w.transcribe_pcm16(pcm) is None and len(calls) == 1   # in backoff
    assert w.available is False
    clock[0] += onboard_stt.RETRY_BASE_S + 1
    assert w.available is True
    assert w.transcribe_pcm16(pcm) == "ok" and len(calls) == 2   # recovered


def test_thread_default_is_capped(monkeypatch):
    monkeypatch.delenv(onboard_stt.THREADS_ENV, raising=False)
    assert onboard_stt._env_threads() <= 2
    monkeypatch.setenv(onboard_stt.THREADS_ENV, "64")
    import os
    assert onboard_stt._env_threads() <= (os.cpu_count() or 64)
