"""REQ #221 (redo of #219): the hold runs from the last audio *received*,
a reply always closes when the pump stops, queue clears/drains are counted,
and a server bot-started-speaking boundary splits replies."""
import asyncio
import logging
from types import SimpleNamespace

import numpy as np
import pytest

from reachy_subconscious_expression_app.conversation import reply_audio_meter as ram

SR = 48000


def _done(caplog):
    return [r.getMessage() for r in caplog.records if " done: " in r.getMessage()]


def _started(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().endswith("started")]


def test_writes_do_not_extend_the_hold(caplog):
    caplog.set_level(logging.INFO, logger=ram.LOGGER_NAME)
    m = ram.ReplyAudioMeter(gap_s=0.6)
    m.received(960, SR, now=0.0)
    m.queued(960, SR, now=0.0)
    m.written(960, SR, now=0.5)
    m.poll(now=0.65)
    assert len(_done(caplog)) == 1


def test_pending_audio_holds_the_reply_until_written(caplog):
    caplog.set_level(logging.INFO, logger=ram.LOGGER_NAME)
    m = ram.ReplyAudioMeter(gap_s=0.6)
    m.received(SR, SR, now=0.0)
    m.queued(SR, SR, now=0.0)
    m.written(SR // 5, SR, now=0.1)
    m.poll(now=0.7)
    assert _done(caplog) == []
    m.written(SR * 4 // 5, SR, now=0.9)
    m.poll(now=1.0)
    (line,) = _done(caplog)
    assert "written=2 frames/1.00s" in line and "closed_by=idle" in line


def test_a_stalled_queue_closes_after_the_stall_limit(caplog):
    caplog.set_level(logging.INFO, logger=ram.LOGGER_NAME)
    m = ram.ReplyAudioMeter(gap_s=0.6, pending_stall_s=5.0)
    m.received(2 * SR, SR, now=0.0)
    m.queued(2 * SR, SR, now=0.0)
    m.poll(now=4.0)
    assert _done(caplog) == []
    m.poll(now=5.1)
    (line,) = _done(caplog)
    assert "left_in_queue=2.00s" in line and "closed_by=stall" in line


def test_close_ends_an_open_reply_once(caplog):
    caplog.set_level(logging.INFO, logger=ram.LOGGER_NAME)
    m = ram.ReplyAudioMeter()
    m.close("pump_stopped")
    assert _done(caplog) == []
    m.received(960, SR, now=0.0)
    m.queued(960, SR, now=0.0)
    m.close("pump_stopped", now=0.1)
    m.close("pump_stopped", now=0.2)
    (line,) = _done(caplog)
    assert "closed_by=pump_stopped" in line


def test_drained_items_count_with_reason_and_release_the_hold(caplog):
    caplog.set_level(logging.INFO, logger=ram.LOGGER_NAME)
    m = ram.ReplyAudioMeter(gap_s=0.6)
    m.received(SR, SR, now=0.0)
    m.queued(SR, SR, now=0.0)
    m.drained_item((SR, np.zeros((1, SR), dtype=np.int16)), "interrupt")
    m.drained_item("not audio", "interrupt")
    m.poll(now=0.7)
    (line,) = _done(caplog)
    assert "drained=1 frames/1.00s (interrupt=1)" in line


def test_a_player_clear_counts_pending_as_dropped(caplog):
    caplog.set_level(logging.INFO, logger=ram.LOGGER_NAME)
    m = ram.ReplyAudioMeter(gap_s=0.6)
    m.received(SR, SR, now=0.0)
    m.queued(SR, SR, now=0.0)
    m.written(SR // 5, SR, now=0.1)
    m.cleared("console_clear")
    m.poll(now=0.7)
    (line,) = _done(caplog)
    assert "drained=1 frames/0.80s (console_clear=1)" in line
    assert "left_in_queue=0.00s" in line


def test_server_boundary_splits_replies(caplog):
    caplog.set_level(logging.INFO, logger=ram.LOGGER_NAME)
    m = ram.ReplyAudioMeter(gap_s=0.6)
    m.server_boundary()  # nothing open: no empty reply
    m.received(960, SR, now=0.0)
    m.server_boundary()
    m.received(960, SR, now=0.2)
    lines = _done(caplog)
    assert len(lines) == 1 and "closed_by=server_boundary" in lines[0]
    assert len(_started(caplog)) == 2


def test_analyzer_regex_still_reads_the_written_hop(caplog):
    import re
    caplog.set_level(logging.INFO, logger=ram.LOGGER_NAME)
    m = ram.ReplyAudioMeter()
    m.received(960, SR, now=0.0)
    m.queued(960, SR, now=0.0)
    m.written(960, SR, now=0.0)
    m.close("pump_stopped", now=0.1)
    (line,) = _done(caplog)
    mo = re.search(r"pipecat reply #(\d+) done: received=(\d+) frames.*written=(\d+) frames/([\d.]+)s", line)
    assert mo and mo.group(3) == "1" and mo.group(4) == "0.02"


def test_local_drains_meter_what_they_drop(monkeypatch):
    pytest.importorskip("fastrtc")  # local_pipeline imports it; robot-only dep
    from reachy_subconscious_expression_app.conversation import local_pipeline as lp
    seen = []
    monkeypatch.setattr(ram, "METER", SimpleNamespace(
        drained_item=lambda item, reason: seen.append(reason)))
    q = asyncio.Queue()
    q.put_nowait((SR, np.zeros((1, 10), dtype=np.int16)))
    lp.LocalPipelineHandler._drain_output_queue(SimpleNamespace(output_queue=q))
    q.put_nowait((SR, np.zeros((1, 10), dtype=np.int16)))
    q.put_nowait(lp.AdditionalOutputs({"role": "user", "content": "x"}))
    lp.LocalPipelineHandler._drain_audio_only(SimpleNamespace(output_queue=q))
    assert seen == ["drain", "barge"]
    assert q.qsize() == 1


def test_pump_exit_closes_the_reply(monkeypatch):
    pytest.importorskip("fastrtc")  # local_pipeline imports it; robot-only dep
    from reachy_subconscious_expression_app.conversation import local_pipeline as lp
    from reachy_subconscious_expression_app.conversation import pipecat_client
    closed = []
    monkeypatch.setattr(ram, "METER", SimpleNamespace(
        close=lambda reason, now=None: closed.append(reason)))
    monkeypatch.setattr(pipecat_client, "get_client", lambda: SimpleNamespace(ready=True))
    ns = SimpleNamespace(_running=False)
    ns._pump_pipecat_playback_loop = lambda: lp.LocalPipelineHandler._pump_pipecat_playback_loop(ns)
    asyncio.run(lp.LocalPipelineHandler._pump_pipecat_playback(ns))
    assert closed == ["pump_stopped"]


def test_rtvi_bot_started_speaking_marks_a_boundary(monkeypatch):
    from reachy_subconscious_expression_app.conversation import pipecat_client as pc
    marks = []
    monkeypatch.setattr(ram, "METER", SimpleNamespace(server_boundary=lambda: marks.append(1)))
    pc.note_rtvi_text('{"label":"rtvi-ai","type":"bot-started-speaking"}')
    pc.note_rtvi_text('{"label":"rtvi-ai","type":"bot-stopped-speaking"}')
    assert marks == [1]


def test_console_player_clear_is_metered(monkeypatch):
    from reachy_subconscious_expression_app.conscious import conv_manager as cm
    cleared, flushed = [], []
    monkeypatch.setattr(ram, "METER", SimpleNamespace(cleared=lambda reason: cleared.append(reason)))
    media = SimpleNamespace(audio=SimpleNamespace(clear_player=lambda: flushed.append(1), other=7))
    sm = cm._SuppressedMedia(media)
    sm.audio.clear_player()
    assert flushed == [1] and cleared == ["console_clear"] and sm.audio.other == 7
