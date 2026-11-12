"""Unit tests for audio defect fixes (issue #53).

Covers: TTS raw-PCM ingest + RIFF-safe header strip, mic channel-0
(no stereo mean cancel), and related local_pipeline behaviour.
"""

from __future__ import annotations

import io
import wave
from unittest.mock import MagicMock

import numpy as np
import pytest

pytest.importorskip("fastrtc")

from reachy_subconscious_expression_app.conversation.local_pipeline import (
    LocalPipelineHandler,
    _try_strip_wav_header,
)


class DummyDeps:
    head_wobbler = None
    movement_manager = None


def _wav_bytes(sr: int = 24000, n: int = 480) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        pcm = (np.sin(np.linspace(0, 1, n)) * 5000).astype(np.int16)
        wf.writeframes(pcm.tobytes())
    return buf.getvalue()


def test_try_strip_wav_header_requires_riff_wave():
    """Stray ASCII 'data' in PCM must not be treated as a WAV header."""
    buf = bytearray(b"xxxxdataxxxx" + b"\x00\x00\x00\x00" + b"\x01\x00" * 10)
    done, sr = _try_strip_wav_header(buf)
    assert done is False
    assert sr is None
    assert buf.startswith(b"xxxxdata")  # untouched


def test_try_strip_wav_header_strips_real_wav():
    raw = _wav_bytes()
    buf = bytearray(raw)
    done, sr = _try_strip_wav_header(buf)
    assert done is True
    assert sr == 24000
    assert len(buf) > 0
    assert not buf.startswith(b"RIFF")


def test_to_pcm16_mono_selects_channel0_not_mean():
    """Inverted stereo must not cancel when selecting ch0 (AEC path)."""
    speech = (0.25 * np.sin(np.linspace(0, 20 * np.pi, 200))).astype(np.float32)
    stereo = np.stack([speech, -speech], axis=-1)  # (N, 2)
    out = LocalPipelineHandler._to_pcm16_mono(stereo)
    assert out.dtype == np.int16
    assert int(np.max(np.abs(out))) > 1000  # not zeroed by mean


def test_to_pcm16_mono_channel_major_selects_first():
    speech = (0.25 * np.sin(np.linspace(0, 20 * np.pi, 200))).astype(np.float32)
    # (C, N) layout
    stacked = np.stack([speech, np.zeros_like(speech)], axis=0)
    out = LocalPipelineHandler._to_pcm16_mono(stacked)
    assert int(np.max(np.abs(out))) > 1000


@pytest.mark.asyncio
async def test_tts_raw_pcm_without_wav_header_is_played():
    handler = LocalPipelineHandler(deps=DummyDeps())
    n = 2400
    pcm = (np.sin(np.linspace(0, 20 * np.pi, n)) * 8000).astype(np.int16).tobytes()

    class FakeCtx:
        status_code = 200
        headers = {"content-type": "application/octet-stream"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        async def aiter_bytes(self):
            yield pcm

    mock = MagicMock()
    mock.stream.return_value = FakeCtx()
    mock.is_closed = False
    handler._http_client = mock

    await handler._stream_tts_sentence("hello")
    items = []
    while not handler.output_queue.empty():
        items.append(await handler.output_queue.get())
    assert len(items) >= 1
    assert getattr(handler, "_tts_play_bytes", 0) > 0
    sr, chunk = items[0]
    assert sr == 24000
    assert chunk.dtype == np.int16


@pytest.mark.asyncio
async def test_tts_false_data_substring_still_plays_as_raw_pcm():
    """Binary containing ASCII 'data' but no RIFF must play as raw PCM."""
    handler = LocalPipelineHandler(deps=DummyDeps())
    prefix = b"xxxxdataxxxx" + b"\x00\x00\x00\x00"
    samples = (np.ones(500, dtype=np.int16) * 1000).tobytes()
    blob = prefix + samples

    class FakeCtx:
        status_code = 200
        headers = {"content-type": "audio/pcm"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        async def aiter_bytes(self):
            yield blob

    mock = MagicMock()
    mock.stream.return_value = FakeCtx()
    mock.is_closed = False
    handler._http_client = mock
    await handler._stream_tts_sentence("hello")
    assert getattr(handler, "_tts_play_bytes", 0) > 0


@pytest.mark.asyncio
async def test_tts_valid_wav_still_works():
    handler = LocalPipelineHandler(deps=DummyDeps())
    wav = _wav_bytes(24000, 480)

    class FakeCtx:
        status_code = 200
        headers = {"content-type": "audio/wav"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        async def aiter_bytes(self):
            mid = len(wav) // 2
            yield wav[:mid]
            yield wav[mid:]

    mock = MagicMock()
    mock.stream.return_value = FakeCtx()
    mock.is_closed = False
    handler._http_client = mock
    await handler._stream_tts_sentence("hi")
    assert getattr(handler, "_tts_play_bytes", 0) > 0
