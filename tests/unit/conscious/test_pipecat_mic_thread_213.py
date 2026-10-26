"""#213: Pipecat mic pacing + Opus encode on a dedicated thread/loop, fed
straight from the conv mic reader thread; recv() on the main loop only pops
ready packets. A stalled main loop must not stop pacing or drop mic."""

from __future__ import annotations

import asyncio
import time

import numpy as np
import pytest

from reachy_subconscious_expression_app.conversation import pipecat_mic_thread as mt


class _FakePacer:
    """Stands in for PacedPcmTrack: one 'packet' per 20 ms, built from input."""

    def __init__(self, q):
        self.q = q
        self.n = 0
        self.got = []

    async def recv(self):
        await asyncio.sleep(0.02)
        while True:
            try:
                self.got.append(self.q.get_nowait())
            except asyncio.QueueEmpty:
                break
        self.n += 1
        return ("pkt", self.n)


@pytest.mark.parametrize("raw,want", [(None, False), ("0", False), ("1", True)])
def test_flag(monkeypatch, raw, want):
    if raw is None:
        monkeypatch.delenv(mt.ENV, raising=False)
    else:
        monkeypatch.setenv(mt.ENV, raw)
    assert mt.enabled() is want


def test_bad_flag_raises(monkeypatch):
    monkeypatch.setenv(mt.ENV, "on")
    with pytest.raises(ValueError):
        mt.enabled()


def test_pacing_continues_while_main_loop_is_blocked():
    async def main():
        pacers = []
        s = mt.ThreadedMicSender(make_pacer=lambda q: pacers.append(_FakePacer(q)) or pacers[-1])
        s.start()
        try:
            first = await asyncio.wait_for(s.recv(), 2)
            assert first[0] == "pkt"
            time.sleep(0.5)  # main loop stalled: the sender thread must keep going
            assert s.ready_count() >= 15
            s.push(b"\x01\x00" * 320)
            for _ in range(50):
                await asyncio.sleep(0.02)
                if pacers[0].got:
                    break
            assert pacers[0].got == [b"\x01\x00" * 320]
            got = [await s.recv() for _ in range(5)]
            assert [p[1] for p in got] == sorted(p[1] for p in got)
        finally:
            s.stop()
        assert not s.thread_alive()
    asyncio.run(main())


def test_push_preroll_keeps_type():
    from reachy_subconscious_expression_app.conversation.pipecat_client import MicPreroll

    async def main():
        pacers = []
        s = mt.ThreadedMicSender(make_pacer=lambda q: pacers.append(_FakePacer(q)) or pacers[-1])
        s.start()
        try:
            s.input.put_nowait(MicPreroll(b"\x00\x00" * 10))
            for _ in range(50):
                await asyncio.sleep(0.02)
                if pacers[0].got:
                    break
            assert isinstance(pacers[0].got[0], MicPreroll)
        finally:
            s.stop()
    asyncio.run(main())


def test_pacer_error_fails_loudly():
    class _Boom:
        def __init__(self, q):
            pass

        async def recv(self):
            raise RuntimeError("encode broke")

    async def main():
        s = mt.ThreadedMicSender(make_pacer=_Boom)
        try:
            # start() or recv() raises, whichever sees the failure first
            with pytest.raises(RuntimeError, match="mic send thread failed"):
                s.start()
                await asyncio.wait_for(s.recv(), 2)
        finally:
            s.stop()
    asyncio.run(main())


def test_reader_tap_feeds_live_sender_only():
    class _S:
        live = False

        def __init__(self):
            self.pushed = []

        def push(self, b):
            self.pushed.append(b)

    s = _S()
    tap = mt.reader_tap(16000)
    mt.set_active(s)
    try:
        frame = np.full((320, 2), 0.5, dtype=np.float32)
        tap(frame)
        assert s.pushed == []          # not live yet: feed() owns the pre-roll
        s.live = True
        tap(frame)
        assert len(s.pushed) == 1
        pcm = np.frombuffer(s.pushed[0], dtype=np.int16)
        assert pcm.size == 320 and pcm[0] == 16383
        tap(np.zeros((640,), dtype=np.float32))  # mono frame: second push
        assert len(s.pushed) == 2
    finally:
        mt.set_active(None)
    tap(frame)                     # no active sender: nothing pushed
    assert len(s.pushed) == 2


def test_reader_tap_resamples_to_16k():
    class _S:
        live = True
        pushed = []

        def push(self, b):
            self.pushed.append(b)

    s = _S()
    mt.set_active(s)
    try:
        mt.reader_tap(48000)(np.zeros(960, dtype=np.float32))
    finally:
        mt.set_active(None)
    assert np.frombuffer(s.pushed[0], dtype=np.int16).size == 320


def test_mic_pump_calls_tap_on_reader_thread():
    import threading
    from reachy_subconscious_expression_app.conscious.conv_mic_pump import MicPump

    seen = []
    frames = iter([np.zeros(4, dtype=np.float32)] * 3)

    async def main():
        pump = MicPump(lambda: next(frames, None), asyncio.get_running_loop(),
                       tap=lambda f: seen.append(threading.current_thread().name))
        pump.start()
        await asyncio.sleep(0.2)
        pump.stop()
    asyncio.run(main())
    assert seen and all(n == "conv-mic-reader" for n in seen)


def test_client_feed_skips_queue_once_sender_is_live():
    from reachy_subconscious_expression_app.conversation import pipecat_client as pc

    class _Q:
        def __init__(self):
            self.items = []

        def put_nowait(self, x):
            self.items.append(x)

    c = pc.PipecatClient.__new__(pc.PipecatClient)
    c._closed = False
    c._ready = True
    c._audio = _Q()
    c._mic_sender = None
    c.feed(b"\x00\x00")
    assert c._audio.items == [b"\x00\x00"]

    class _Live:
        live = True
    c._mic_sender = _Live()
    c.feed(b"\x01\x00")
    assert c._audio.items == [b"\x00\x00"]


def test_live_follows_client_readiness_and_stop():
    s = mt.ThreadedMicSender(make_pacer=_FakePacer)
    state = {"ready": False}
    s.live_fn = lambda: state["ready"]
    assert s.live is False
    state["ready"] = True
    assert s.live is True
    s._stopping = True
    assert s.live is False


def test_input_before_start_fails_loudly():
    s = mt.ThreadedMicSender(make_pacer=_FakePacer)
    with pytest.raises(RuntimeError, match="not started"):
        s.input.put_nowait(b"\x00\x00")


def test_track_is_single_consumer():
    pytest.importorskip("aiortc")
    s = mt.ThreadedMicSender(make_pacer=_FakePacer)
    s.track()
    with pytest.raises(RuntimeError, match="single consumer"):
        s.track()


@pytest.mark.asyncio
async def test_client_stop_does_not_block_event_loop(monkeypatch):
    from reachy_subconscious_expression_app.conversation import pipecat_client as pc

    class _Slow:
        def stop(self):
            time.sleep(0.3)
    c = pc.PipecatClient.__new__(pc.PipecatClient)
    c._mic_sender = _Slow()
    ticks = []

    async def _ticker():
        for _ in range(10):
            ticks.append(time.monotonic())
            await asyncio.sleep(0.02)
    t = asyncio.ensure_future(_ticker())
    await c._stop_mic_sender()
    await t
    assert c._mic_sender is None
    assert len(ticks) >= 8
