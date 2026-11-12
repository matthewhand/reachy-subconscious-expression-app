"""The wake pre-roll must survive the gap before aiortc starts reading (#203).

Live (r202b): _mark_ready queued the 5.8 s wake pre-roll, but aiortc only
calls the track's recv() once DTLS is up (~1 s later). Meanwhile the conv
mic pump flushed its backlog through feed(); the 50-chunk queue filled and
feed() silently evicted the oldest item -- the pre-roll. Q0 (said between
wake and live) was never heard, and the live burst was then cut by the lag
cap as "speech backlog".
"""

from __future__ import annotations

import asyncio
import logging

import numpy as np

from reachy_subconscious_expression_app.conversation import pipecat_client as pc
from reachy_subconscious_expression_app.conversation import wake_preroll as wp


def _client() -> pc.PipecatClient:
    client = pc.PipecatClient()
    client._closed = False
    client._ready = False
    client._audio = asyncio.Queue(maxsize=getattr(pc, "MIC_FEED_QUEUE_MAX", 50))
    client._wake_preroll_due = True
    return client


def _chunk(v: int) -> bytes:
    return np.full(320, v, dtype=np.int16).tobytes()  # 20 ms @ 16 kHz


def test_preroll_is_never_evicted_by_a_live_burst(monkeypatch, caplog):
    speech = np.full(16000 * 3, 8000, dtype=np.int16).tobytes()
    monkeypatch.setattr(wp, "take", lambda: speech)
    client = _client()
    client._mark_ready()
    cap = client._audio.maxsize
    with caplog.at_level(logging.WARNING, logger=pc.logger.name):
        for i in range(cap + 40):
            client.feed(_chunk(100 + i % 50))
    first = client._audio.get_nowait()
    assert isinstance(first, pc.MicPreroll), "pre-roll evicted by live audio"
    assert client._audio.qsize() == cap - 1
    assert any("pipecat mic: feed queue full" in r.getMessage() for r in caplog.records), (
        "dropping live mic audio must be logged, never silent"
    )


def test_session_queue_holds_seconds_not_one_second():
    # aiortc starts reading ~1 s after connect; a 20 ms-chunk queue must hold
    # that plus a conv-mic pump flush without dropping anything.
    assert pc.new_mic_queue().maxsize * 0.02 >= 4.0


def test_two_second_burst_before_first_recv_loses_nothing(monkeypatch):
    monkeypatch.setattr(wp, "take", lambda: _chunk(8000) * 50)
    client = _client()
    client._audio = pc.new_mic_queue()
    client._mark_ready()
    for _ in range(100):  # 2 s of live mic before aiortc's first recv()
        client.feed(_chunk(300))
    assert client._audio.qsize() == 101
    assert client.mic_feed_dropped == 0
