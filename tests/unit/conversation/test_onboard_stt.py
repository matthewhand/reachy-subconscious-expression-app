"""On-board STT (faster-whisper) for the local pipeline: lazy/warm model,
LOCAL_STT_MODE routing (auto prefers remote / onboard / remote), fallback
to on-board when remote is empty or down, no runtime downloads by default.
Fake model: no ctranslate2."""

from __future__ import annotations

import asyncio
import io
import wave
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest

pytest.importorskip("fastrtc")

from reachy_subconscious_expression_app.conversation import onboard_stt
from reachy_subconscious_expression_app.conversation.local_pipeline import (
    LocalPipelineHandler,
)


class _FakeModel:
    def __init__(self, text="hello reachy"):
        self.text, self.calls = text, []

    def transcribe(self, audio, **kw):
        self.calls.append((audio, kw))
        return iter([SimpleNamespace(text=f" {self.text} ")]), SimpleNamespace()


def _loader_for(model, log):
    def _load(name, threads, local_only):
        log.append((name, threads, local_only))
        return model
    return _load


def _wav(seconds=0.5, rate=16000):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes((np.sin(np.linspace(0, 50, int(rate * seconds))) * 8000)
                       .astype(np.int16).tobytes())
    return buf.getvalue()


@pytest.fixture
def fake(monkeypatch):
    model, loads = _FakeModel(), []
    monkeypatch.setattr(onboard_stt, "_shared",
                        onboard_stt.OnboardWhisper("base.en",
                                                   loader=_loader_for(model, loads)))
    return model, loads


def _handler(remote_text="remote words"):
    h = LocalPipelineHandler(deps=None)
    h._transcribe_remote = AsyncMock(return_value=remote_text)
    return h


# ---- OnboardWhisper ------------------------------------------------------

def test_lazy_single_load_and_local_only_by_default(fake, monkeypatch):
    model, loads = fake
    monkeypatch.delenv(onboard_stt.DOWNLOAD_ENV, raising=False)
    inst = onboard_stt.shared()
    assert not inst.loaded and loads == []               # lazy
    pcm = np.zeros(8000, dtype=np.int16).tobytes()
    assert inst.transcribe_pcm16(pcm) == "hello reachy"
    assert inst.transcribe_pcm16(pcm) == "hello reachy"
    # once, no download; default threads capped (issue #56, C8)
    assert loads == [("base.en", onboard_stt._env_threads(), True)]
    assert onboard_stt._env_threads() <= onboard_stt.DEFAULT_THREADS
    audio, kw = model.calls[0]
    assert audio.dtype == np.float32 and len(audio) == 8000
    assert kw["language"] == "en" and kw["beam_size"] == 1
    assert kw["vad_filter"] is False                     # pipeline already VADs


def test_download_and_threads_opt_in(monkeypatch):
    loads = []
    monkeypatch.setenv(onboard_stt.DOWNLOAD_ENV, "1")
    monkeypatch.setenv(onboard_stt.THREADS_ENV, "2")
    inst = onboard_stt.OnboardWhisper("tiny.en", loader=_loader_for(_FakeModel(), loads))
    inst.warm()
    assert loads == [("tiny.en", 2, False)]


def test_load_failure_reports_unavailable_once():
    calls = []

    def _boom(*a):
        calls.append(a)
        raise FileNotFoundError("model not in cache")

    inst = onboard_stt.OnboardWhisper("base.en", loader=_boom)
    assert inst.transcribe_pcm16(b"\0\0" * 100) is None
    assert inst.transcribe_pcm16(b"\0\0" * 100) is None
    assert len(calls) == 1 and inst.available is False   # no retry storm


@pytest.mark.parametrize("raw,want", [(None, "auto"), ("onboard", "onboard"),
                                      ("REMOTE", "remote"), ("banana", "auto")])
def test_mode_parsing(monkeypatch, raw, want):
    if raw is None:
        monkeypatch.delenv(onboard_stt.MODE_ENV, raising=False)
    else:
        monkeypatch.setenv(onboard_stt.MODE_ENV, raw)
    assert onboard_stt.stt_mode() == want


# ---- LocalPipelineHandler routing ----------------------------------------

def test_auto_uses_remote_even_when_onboard_ready(fake):
    model, _ = fake
    h = _handler()
    assert asyncio.run(h._transcribe_audio(_wav())) == "remote words"
    h._transcribe_remote.assert_awaited_once()
    assert model.calls == []


def test_auto_falls_back_to_remote_when_onboard_unavailable():
    # conftest default: on-board unavailable
    h = _handler()
    assert asyncio.run(h._transcribe_audio(_wav())) == "remote words"
    h._transcribe_remote.assert_awaited_once()


def test_auto_falls_back_when_onboard_raises(fake):
    model, _ = fake
    model.transcribe = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("oom"))
    h = _handler()
    assert asyncio.run(h._transcribe_audio(_wav())) == "remote words"


def test_onboard_mode_never_calls_remote(monkeypatch):
    monkeypatch.setenv(onboard_stt.MODE_ENV, "onboard")
    h = _handler()                                       # on-board unavailable
    assert asyncio.run(h._transcribe_audio(_wav())) == ""
    h._transcribe_remote.assert_not_awaited()


def test_remote_mode_skips_onboard(fake, monkeypatch):
    model, loads = fake
    monkeypatch.setenv(onboard_stt.MODE_ENV, "remote")
    h = _handler()
    assert asyncio.run(h._transcribe_audio(_wav())) == "remote words"
    assert loads == [] and model.calls == []


def test_silence_from_onboard_is_not_a_fallback(fake, monkeypatch):
    monkeypatch.setenv(onboard_stt.MODE_ENV, "onboard")
    model, _ = fake
    model.text = ""
    h = _handler()
    assert asyncio.run(h._transcribe_audio(_wav())) == ""
    h._transcribe_remote.assert_not_awaited()


def test_start_up_warms_onboard_model_only_in_onboard_mode(fake, monkeypatch):
    _model, loads = fake
    started = []
    monkeypatch.setattr(onboard_stt, "warm_in_background",
                        lambda: started.append(True))
    monkeypatch.setenv(onboard_stt.MODE_ENV, "onboard")
    h = LocalPipelineHandler(deps=None)
    asyncio.run(h.start_up())
    assert started == [True]
    asyncio.run(h.shutdown())


def test_start_up_auto_does_not_warm_onboard(fake, monkeypatch):
    started = []
    monkeypatch.setattr(onboard_stt, "warm_in_background",
                        lambda: started.append(True))
    monkeypatch.delenv(onboard_stt.MODE_ENV, raising=False)
    h = LocalPipelineHandler(deps=None)
    asyncio.run(h.start_up())
    assert started == []
    asyncio.run(h.shutdown())
