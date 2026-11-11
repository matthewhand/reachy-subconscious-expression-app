"""Per-reply Pipecat audio accounting: received -> queued -> written to speaker."""
from __future__ import annotations

import logging

from reachy_subconscious_expression_app.conversation.reply_audio_meter import (
    LOGGER_NAME, ReplyAudioMeter,
)


def _lines(caplog):
    return [r.getMessage() for r in caplog.records if r.name == LOGGER_NAME]


def test_one_reply_logs_received_queued_and_written_totals(caplog):
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    m = ReplyAudioMeter(gap_s=0.6)
    for i in range(50):  # 50 x 20 ms @ 48 kHz = 1.0 s
        t = 10.0 + i * 0.02
        m.received(960, 48000, now=t)
        m.queued(320, 16000, now=t)
        m.written(320, 16000, now=t)
    m.poll(now=11.0)  # gap not yet reached
    assert not any("done" in s for s in _lines(caplog))
    m.poll(now=11.7)
    done = [s for s in _lines(caplog) if "done" in s]
    assert len(done) == 1
    s = done[0]
    assert "reply #1" in s
    assert "received=50 frames/1.00s" in s
    assert "queued=50 frames/1.00s" in s
    assert "written=50 frames/1.00s" in s
    assert "skipped=0 frames/0.00s" in s
    assert any("reply #1 started" in x for x in _lines(caplog))


def test_a_gap_splits_replies_and_numbers_them(caplog):
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    m = ReplyAudioMeter(gap_s=0.6)
    m.received(960, 48000, now=1.0)
    m.poll(now=2.0)
    m.received(960, 48000, now=5.0)
    m.poll(now=6.0)
    done = [s for s in _lines(caplog) if "done" in s]
    assert [("reply #1" in done[0]), ("reply #2" in done[1])] == [True, True]


def test_skipped_audio_is_counted_with_reason_and_warned(caplog):
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    m = ReplyAudioMeter(gap_s=0.6)
    m.received(960, 48000, now=1.0)
    m.skipped(960, 48000, "stale_gen", now=1.0)
    m.poll(now=2.0)
    done = [r for r in caplog.records if r.name == LOGGER_NAME and "done" in r.getMessage()]
    assert "skipped=1 frames/0.02s (stale_gen=1)" in done[0].getMessage()
    assert done[0].levelno == logging.WARNING  # nothing reached the speaker


def test_written_without_an_open_reply_is_ignored(caplog):
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    m = ReplyAudioMeter(gap_s=0.6)
    m.written(320, 16000, now=1.0)  # e.g. local TTS / cue outside a Pipecat reply
    m.poll(now=5.0)
    assert _lines(caplog) == []


def test_reply_where_nothing_was_written_warns(caplog):
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    m = ReplyAudioMeter(gap_s=0.6)
    m.received(960, 48000, now=1.0)
    m.queued(320, 16000, now=1.0)
    m.poll(now=2.0)  # #221: queued audio still pending holds the reply
    assert not [r for r in caplog.records if "done" in r.getMessage()]
    m.poll(now=1.0 + m.pending_stall_s + 0.1)
    rec = [r for r in caplog.records if r.name == LOGGER_NAME and "done" in r.getMessage()][0]
    assert rec.levelno == logging.WARNING
    assert "written=0 frames/0.00s" in rec.getMessage()
