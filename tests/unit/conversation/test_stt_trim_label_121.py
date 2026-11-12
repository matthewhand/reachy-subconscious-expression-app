"""Issue #121 — trim utterance silence before STT; never double the STT suffix."""

from __future__ import annotations

import importlib
import io
import sys
import types
import wave
from unittest.mock import AsyncMock

import numpy as np
import pytest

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
    for name, mod in (
        ("fastrtc", fr),
        ("reachy_mini_conversation_app", root),
        ("reachy_mini_conversation_app.conversation_handler", ch),
        ("reachy_mini_conversation_app.tools", tools),
        ("reachy_mini_conversation_app.tools.core_tools", ct),
    ):
        monkeypatch.setitem(sys.modules, name, mod)


def _pcm(parts: list[tuple[float, float]], rate: int = 16000) -> bytes:
    """Build int16 PCM from (seconds, amplitude) segments. amp 0..1."""
    chunks = []
    for seconds, amp in parts:
        n = int(rate * seconds)
        if amp <= 0:
            chunks.append(np.zeros(n, dtype=np.int16))
        else:
            t = np.linspace(0, seconds * 40, n, endpoint=False)
            chunks.append((np.sin(2 * np.pi * t) * (amp * 20000)).astype(np.int16))
    return np.concatenate(chunks).tobytes()


def _wav_from_pcm(pcm: bytes, rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(pcm)
    return buf.getvalue()


def test_display_stt_label_never_doubles(monkeypatch):
    monkeypatch.setenv(remote_stt.PRIMARY_LABEL_ENV, "MOSS STT")
    monkeypatch.setenv(remote_stt.FALLBACK_LABEL_ENV, "Whisper STT")
    assert remote_stt.display_stt_label(remote_stt.primary_label()) == "MOSS STT"
    assert remote_stt.display_stt_label(remote_stt.fallback_label()) == "Whisper STT"
    notes = remote_stt.stack_notes()
    assert "MOSS STT STT" not in notes
    assert "Whisper STT STT" not in notes
    assert "MOSS STT" in notes


def test_display_stt_label_appends_when_missing():
    assert remote_stt.display_stt_label("MOSS") == "MOSS STT"
    assert remote_stt.display_stt_label("Whisper") == "Whisper STT"
    assert remote_stt.display_stt_label("moss stt") == "moss stt"
    assert remote_stt.display_stt_label("") == "STT"


def test_service_tracker_details_do_not_double_stt(monkeypatch):
    monkeypatch.setenv(remote_stt.PRIMARY_LABEL_ENV, "MOSS STT")
    monkeypatch.setenv("LOCAL_STT_URL", "http://stt.example:9002/v1")
    from reachy_subconscious_expression_app.core.service_tracker import ServiceTracker
    tracker = ServiceTracker()
    svc = tracker.get_service("local_stt")
    blob = f"{svc.name} {svc.details}"
    assert "MOSS STT STT" not in blob
    assert "MOSS STT" in blob


def test_trim_silence_removes_lead_and_trail_keeps_pad():
    rate = 16000
    pcm = _pcm([(0.6, 0.0), (0.4, 0.4), (0.8, 0.0)], rate)
    trimmed = remote_stt.trim_silence_pcm16(pcm, rate)
    assert trimmed is not None
    n = len(trimmed) // 2
    # Speech is 400 ms; pad ~200 ms each side → roughly 0.7–0.9 s, not the full 1.8 s.
    assert 0.55 * rate < n < 1.2 * rate
    assert n < len(pcm) // 2
    # Never empty when speech is present.
    assert n > 0


def test_trim_silence_all_silent_is_empty():
    pcm = _pcm([(1.0, 0.0)])
    assert remote_stt.trim_silence_pcm16(pcm, 16000) == b""


def test_trim_silence_sub_frame_silent_clip_is_empty():
    """A 10 ms clip is shorter than one 20 ms frame; treat as silent."""
    pcm = _pcm([(0.01, 0.0)])
    assert len(pcm) == 320  # 160 samples * 2 bytes
    assert remote_stt.trim_silence_pcm16(pcm, 16000) == b""


def test_trim_silence_disabled_returns_original(monkeypatch):
    monkeypatch.setenv(remote_stt.TRIM_ENV, "0")
    pcm = _pcm([(0.5, 0.0), (0.3, 0.4), (0.5, 0.0)])
    assert remote_stt.trim_silence_pcm16(pcm, 16000) == pcm


def test_trim_silence_default_on(monkeypatch):
    monkeypatch.delenv(remote_stt.TRIM_ENV, raising=False)
    assert remote_stt.trim_silence_enabled() is True
    monkeypatch.setenv(remote_stt.TRIM_ENV, "0")
    assert remote_stt.trim_silence_enabled() is False


@pytest.mark.asyncio
async def test_transcribe_audio_trims_before_backends_and_skips_silent(monkeypatch):
    _stub_modules(monkeypatch)
    monkeypatch.delitem(sys.modules, LP, raising=False)
    lp = importlib.import_module(LP)
    h = lp.LocalPipelineHandler(
        deps=None,
        llm_url="http://llm.example/v1",
        tts_url="http://tts.example/v1/audio/speech",
        stt_url="http://stt.example/v1/audio/transcriptions",
        stt_fallback_url="http://stt-fb.example/v1/audio/transcriptions",
    )
    remote = AsyncMock(return_value="yeah")
    onboard = AsyncMock(return_value="yeah")
    h._transcribe_remote = remote
    h._transcribe_onboard = onboard

    silent = _wav_from_pcm(_pcm([(0.8, 0.0)]))
    assert await h._transcribe_audio(silent) == ""
    remote.assert_not_awaited()
    onboard.assert_not_awaited()

    speech = _wav_from_pcm(_pcm([(0.5, 0.0), (0.3, 0.5), (0.6, 0.0)]))
    remote.return_value = "hello"
    text = await h._transcribe_audio(speech)
    assert text == "hello"
    remote.assert_awaited()
    sent = remote.await_args.args[0]
    with wave.open(io.BytesIO(sent), "rb") as wf:
        sent_n = wf.getnframes()
    with wave.open(io.BytesIO(speech), "rb") as wf:
        orig_n = wf.getnframes()
    assert sent_n < orig_n
