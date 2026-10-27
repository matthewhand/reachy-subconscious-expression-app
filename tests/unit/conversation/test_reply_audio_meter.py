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
    m.poll(now=2.0)  # queued frame still pending: waits for the stall limit
    assert not any("done" in s for s in _lines(caplog))
    m.poll(now=6.1)
    rec = [r for r in caplog.records if r.name == LOGGER_NAME and "done" in r.getMessage()][0]
    assert rec.levelno == logging.WARNING
    assert "written=0 frames/0.00s" in rec.getMessage()
    assert "left_in_queue=1 frames/0.02s" in rec.getMessage()


def _feed(m, n, t0, write=True):
    for i in range(n):
        t = t0 + i * 0.02
        m.received(960, 48000, now=t)
        m.queued(320, 16000, now=t)
        if write:
            m.written(320, 16000, now=t)


def test_reply_stays_open_while_queued_audio_waits_for_a_slow_speaker(caplog):
    """A stalled play loop must not close the reply and lose later writes."""
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    m = ReplyAudioMeter(gap_s=0.6, pending_stall_s=5.0)
    _feed(m, 50, 10.0, write=False)  # 1.0 s queued, nothing written yet
    m.poll(now=12.0)  # past gap_s, but 50 frames still pending
    assert not any("done" in s for s in _lines(caplog))
    for i in range(50):  # play loop catches up late
        m.written(320, 16000, now=12.5 + i * 0.02)
    m.poll(now=14.2)
    done = [s for s in _lines(caplog) if "done" in s]
    assert len(done) == 1
    assert "written=50 frames/1.00s" in done[0]
    assert "left_in_queue=0 frames/0.00s" in done[0]


def test_stalled_pending_audio_closes_with_warning_and_unwritten_count(caplog):
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    m = ReplyAudioMeter(gap_s=0.6, pending_stall_s=2.0)
    _feed(m, 50, 10.0, write=False)
    for i in range(10):
        m.written(320, 16000, now=11.0 + i * 0.02)
    m.poll(now=12.0)
    assert not any("done" in s for s in _lines(caplog))
    m.poll(now=13.5)  # 2 s since the last write: speaker path is stuck
    recs = [r for r in caplog.records if r.name == LOGGER_NAME and "done" in r.getMessage()]
    assert len(recs) == 1
    assert recs[0].levelno == logging.WARNING
    assert "left_in_queue=40 frames/0.80s" in recs[0].getMessage()


def test_drained_frames_are_counted_and_do_not_hold_the_reply_open(caplog):
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    m = ReplyAudioMeter(gap_s=0.6, pending_stall_s=5.0)
    _feed(m, 50, 10.0, write=False)
    for i in range(20):
        m.written(320, 16000, now=11.0 + i * 0.02)
    for _ in range(30):
        m.drained_item((16000, [0] * 320), "interrupt", now=11.5)
    m.poll(now=12.2)
    done = [s for s in _lines(caplog) if "done" in s]
    assert len(done) == 1
    assert "drained=30 frames/0.60s (interrupt=30)" in done[0]
    assert "left_in_queue=0 frames/0.00s" in done[0]


def test_drained_item_ignores_non_audio_items():
    m = ReplyAudioMeter(gap_s=0.6)
    _feed(m, 2, 1.0)
    m.drained_item(object(), "interrupt", now=1.1)
    m.drained_item((16000,), "interrupt", now=1.1)
