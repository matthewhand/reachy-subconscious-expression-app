"""The paced mic track reports where its time goes (#203).

Live chats after #202 still logged "lag cap skipped ~3 s of quiet backlog"
every 5 s, so the track sent far less than it received. These stats say
whether that is the clock giving up (resyncs after loop stalls) or slow
recv -> encode -> send cycles.
"""

from __future__ import annotations

import asyncio
import logging

import numpy as np
import pytest

from reachy_subconscious_expression_app.conversation import pipecat_client as pc


def test_report_waits_for_the_window_then_resets():
    st = pc.MicPacingStats(100.0)
    st.note_fed(pc.MIC_RATE * 5)
    st.note_sent(pc.MIC_RATE * 4, silent=False)
    st.note_sent(pc.MIC_FRAME, silent=True)
    st.note_late(0.45, resynced=True)
    st.note_late(0.05, resynced=False)
    st.note_sleep(0.01, 0.31)
    st.note_gap(0.010)
    st.note_gap(0.030)
    assert st.maybe_report(100.0 + pc.MIC_PACING_LOG_S - 0.01) is None
    msg = st.maybe_report(100.0 + pc.MIC_PACING_LOG_S)
    assert "in 5.00 s" in msg
    assert "sent 4.02 s" in msg
    assert "silence 0.02 s" in msg
    assert "resyncs 1 lost 0.45 s" in msg
    assert "max late 450 ms" in msg
    assert "loop oversleep max 300 ms" in msg
    assert "gap mean 20.0 ms max 30 ms" in msg
    assert st.fed == 0 and st.resyncs == 0 and st.gap_n == 0


@pytest.mark.asyncio
async def test_track_logs_pacing_while_sending(monkeypatch, caplog):
    monkeypatch.setattr(pc, "MIC_PACING_LOG_S", 0.05)
    q: asyncio.Queue[bytes] = asyncio.Queue()
    track = pc._new_mic_track(q)
    caplog.set_level(logging.INFO, logger=pc.logger.name)
    for _ in range(6):
        q.put_nowait(np.full(320, 500, dtype=np.int16).tobytes())
        await track.next_frame()
    lines = [r.getMessage() for r in caplog.records if "mic pacing" in r.getMessage()]
    assert lines, "no pacing report after the window elapsed"
    assert "resyncs 0" in lines[0]
