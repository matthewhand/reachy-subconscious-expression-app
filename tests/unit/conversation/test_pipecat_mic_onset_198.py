"""Mic → Pipecat must not clip speech onsets (Bark3 drops the first word).

Two places lost the start of speech: ``feed()`` dropped every chunk until
the session was ready (the wake → connect handoff and any reconnect), and
the track's lag cap kept only the newest 100 ms after a loop stall, which
cut the front off speech that arrived during the stall.
"""

from __future__ import annotations

import asyncio
import logging

import numpy as np
import pytest

from reachy_subconscious_expression_app.conversation import pipecat_client as pc

CHUNK_16K = 320  # 20 ms at 16 kHz, the conversation mic chunk


def _chunk(value: int) -> bytes:
    return np.full(CHUNK_16K, value, dtype=np.int16).tobytes()


def _frames_48k(values) -> np.ndarray:
    return np.concatenate([np.full(pc.MIC_FRAME, v, dtype=np.int16) for v in values])


def _client_waiting_for_ready() -> pc.PipecatClient:
    client = pc.PipecatClient()
    client._closed = False
    client._ready = False
    client._audio = asyncio.Queue(maxsize=50)
    return client


def _drain(q: asyncio.Queue) -> list[int]:
    out = []
    while not q.empty():
        out.append(int(np.frombuffer(q.get_nowait(), dtype=np.int16)[0]))
    return out


def test_audio_before_ready_is_sent_as_preroll_in_order():
    client = _client_waiting_for_ready()
    for i in range(1, 31):  # 600 ms spoken while the session connects
        client.feed(_chunk(i))
    assert client._audio.empty(), "nothing is sent before the track is live"
    client._mark_ready()
    client.feed(_chunk(99))
    keep = int(pc.MIC_PREROLL_S * 1000) // 20
    assert _drain(client._audio) == list(range(31 - keep, 31)) + [99]


def test_preroll_is_about_300_ms():
    assert pc.MIC_PREROLL_S == pytest.approx(0.3)


def test_closed_client_buffers_nothing():
    client = _client_waiting_for_ready()
    client._closed = True
    client.feed(_chunk(5))
    client._closed = False
    client._mark_ready()
    assert _drain(client._audio) == []


@pytest.mark.asyncio
async def test_close_discards_stale_preroll():
    client = _client_waiting_for_ready()
    client.feed(_chunk(7))
    await client.close()
    client._closed = False
    client._audio = asyncio.Queue(maxsize=50)
    client.feed(_chunk(8))
    client._mark_ready()
    assert _drain(client._audio) == [8]


def test_lag_cap_keeps_a_speech_onset_and_skips_quiet_backlog():
    # 600 ms of room hum, then 200 ms of speech, all arriving after a stall.
    hum, speech = 300, 8000
    backlog = _frames_48k([hum] * 30 + [speech] * 10)
    kept, quiet, loud = pc.trim_mic_backlog(backlog)
    assert loud == 0
    assert int((kept == speech).sum()) == 10 * pc.MIC_FRAME, "onset clipped"
    guard = int(pc.MIC_PREROLL_S * pc.MIC_RATE)
    assert int((kept == hum).sum()) == guard, "keep 300 ms lead-in before speech"
    assert quiet == backlog.size - kept.size


def test_lag_cap_never_cuts_speech_below_the_hard_cap():
    backlog = _frames_48k([8000] * 40)  # 800 ms of continuous speech
    kept, quiet, loud = pc.trim_mic_backlog(backlog)
    assert kept.size == backlog.size and quiet == 0 and loud == 0


def test_lag_cap_drops_oldest_speech_only_past_the_hard_cap():
    backlog = _frames_48k(list(range(1000, 1000 + 80)))  # 1.6 s, rising, all loud
    kept, quiet, loud = pc.trim_mic_backlog(backlog)
    assert kept.size == pc.MIC_HARD_MAX_PENDING
    assert loud == backlog.size - pc.MIC_HARD_MAX_PENDING
    assert int(kept[-1]) == 1079, "newest audio kept"


def test_quiet_backlog_still_bounds_latency():
    backlog = _frames_48k([300] * 50)  # 1 s of hum
    kept, quiet, loud = pc.trim_mic_backlog(backlog)
    assert kept.size <= int(pc.MIC_PREROLL_S * pc.MIC_RATE)
    assert loud == 0


def test_short_backlog_is_untouched():
    backlog = _frames_48k([300] * 5)
    kept, quiet, loud = pc.trim_mic_backlog(backlog)
    assert kept.size == backlog.size and quiet == loud == 0


@pytest.mark.asyncio
async def test_track_sends_the_onset_after_a_stall(caplog):
    q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=50)
    track = pc._new_mic_track(q)
    await track.next_frame()  # start the clock
    for _ in range(25):  # 500 ms of hum queued during a stall
        q.put_nowait(_chunk(300))
    for _ in range(10):  # then the first 200 ms of speech
        q.put_nowait(_chunk(8000))
    sent = []
    with caplog.at_level(logging.INFO, logger=pc.logger.name):
        for _ in range(30):
            frame = await track.next_frame()
            sent.append(frame.to_ndarray().reshape(-1))
    out = np.concatenate(sent)
    assert int((out == 8000).sum()) == 10 * 3 * CHUNK_16K
    assert "skipped" in caplog.text and "quiet" in caplog.text
