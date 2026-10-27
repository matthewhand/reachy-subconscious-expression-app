"""Frames dropped from the conv output queue are metered, not silently lost."""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import numpy as np

from reachy_subconscious_expression_app.conversation import reply_audio_meter
from reachy_subconscious_expression_app.conversation.local_pipeline import LocalPipelineHandler
from reachy_subconscious_expression_app.conversation.reply_audio_meter import (
    LOGGER_NAME, ReplyAudioMeter,
)


def _setup(monkeypatch, n):
    meter = ReplyAudioMeter(gap_s=0.6, pending_stall_s=5.0)
    monkeypatch.setattr(reply_audio_meter, "METER", meter)
    q: asyncio.Queue = asyncio.Queue()
    for i in range(n):
        meter.received(960, 48000, now=1.0 + i * 0.02)
        meter.queued(320, 16000, now=1.0 + i * 0.02)
        q.put_nowait((16000, np.zeros(320, dtype=np.int16)))
    return meter, SimpleNamespace(output_queue=q)


def _done(caplog):
    return [r.getMessage() for r in caplog.records
            if r.name == LOGGER_NAME and "done" in r.getMessage()]


def test_drain_output_queue_meters_dropped_frames(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    meter, h = _setup(monkeypatch, 5)
    LocalPipelineHandler._drain_output_queue(h, reason="interrupt")
    assert h.output_queue.empty()
    meter.poll(now=2.0)
    done = _done(caplog)
    assert len(done) == 1
    assert "drained=5 frames/0.10s (interrupt=5)" in done[0]
    assert "left_in_queue=0 frames/0.00s" in done[0]


def test_drain_audio_only_meters_frames_and_keeps_transcripts(monkeypatch, caplog):
    from reachy_subconscious_expression_app.conversation import local_pipeline as lp
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    meter, h = _setup(monkeypatch, 3)
    note = lp.AdditionalOutputs({"role": "user", "content": "hi"})
    h.output_queue.put_nowait(note)
    LocalPipelineHandler._drain_audio_only(h)
    assert h.output_queue.qsize() == 1
    meter.poll(now=2.0)
    done = _done(caplog)
    assert len(done) == 1
    assert "drained=3 frames/0.06s (barge=3)" in done[0]
