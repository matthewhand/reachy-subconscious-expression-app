"""The conv event loop must never block on the GStreamer mic pull.

Root cause of the ~32 s Pipecat drop inside the guardian: the stock
``LocalStream.record_loop`` calls ``media.get_audio_sample()`` (a synchronous
``appsink.try_pull_sample(20 ms)``) directly on the conv asyncio loop. The loop
then spends most of its wall time parked in that C call, the aiortc/aioice UDP
socket is drained one datagram per loop iteration, inbound packets back up for
seconds, and the server's RFC 7675 consent checks go unanswered until it
closes the peer connection (~30 s). These tests pin the replacement record loop
that moves the pull onto a reader thread.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import types

import numpy as np
import pytest

from reachy_subconscious_expression_app.conscious import conv_mic_pump as mp


class _BlockingMedia:
    """Fake media whose pull blocks like GStreamer's try_pull_sample(20 ms)."""

    def __init__(self, block_s: float = 0.02, fail_first: int = 0) -> None:
        self.block_s = block_s
        self.n = 0
        self.fail_first = fail_first
        self.threads: set[str] = set()

    def get_input_audio_samplerate(self) -> int:
        return 16000

    def get_audio_sample(self):
        self.threads.add(threading.current_thread().name)
        time.sleep(self.block_s)
        self.n += 1
        if self.n <= self.fail_first:
            raise RuntimeError("appsink went away")
        return np.full((320, 2), float(self.n), dtype=np.float32)


class _Handler:
    def __init__(self) -> None:
        self.frames: list[tuple[int, np.ndarray]] = []

    async def receive(self, frame) -> None:
        self.frames.append(frame)


def _stream(media) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        _robot=types.SimpleNamespace(media=media),
        handler=_Handler(),
        _stop_event=threading.Event(),
    )


async def _stock_record_loop(self) -> None:
    """Verbatim shape of reachy_mini_conversation_app 0.6.2 console.record_loop."""
    rate = self._robot.media.get_input_audio_samplerate()
    while not self._stop_event.is_set():
        frame = self._robot.media.get_audio_sample()
        if frame is not None:
            await self.handler.receive((rate, frame))
        await asyncio.sleep(0)


async def _count_loop_turns(record_loop, stream, window_s: float = 0.3) -> int:
    task = asyncio.get_running_loop().create_task(record_loop(stream))
    turns = 0
    end = time.monotonic() + window_s
    while time.monotonic() < end:
        await asyncio.sleep(0)
        turns += 1
    stream._stop_event.set()
    await asyncio.wait_for(task, timeout=2)
    return turns


def test_stock_record_loop_starves_the_event_loop() -> None:
    """Characterises the bug: ~one loop turn per 20 ms mic pull."""
    stream = _stream(_BlockingMedia())
    turns = asyncio.run(_count_loop_turns(_stock_record_loop, stream))
    assert turns <= 30


def test_nonblocking_record_loop_keeps_the_event_loop_free() -> None:
    media = _BlockingMedia()
    stream = _stream(media)
    turns = asyncio.run(_count_loop_turns(mp.nonblocking_record_loop, stream))
    assert turns > 1000
    # Frames still arrive, in order, at the stock (rate, frame) shape.
    got = stream.handler.frames
    assert len(got) >= 5
    assert all(rate == 16000 for rate, _ in got)
    seq = [float(f[0, 0]) for _, f in got]
    assert seq == sorted(seq)
    # The blocking pull ran on the dedicated reader thread, not the loop thread.
    assert media.threads == {mp.READER_THREAD_NAME}


def test_reader_thread_stops_with_the_record_loop() -> None:
    stream = _stream(_BlockingMedia())
    asyncio.run(_count_loop_turns(mp.nonblocking_record_loop, stream, 0.1))
    time.sleep(0.1)
    alive = [t.name for t in threading.enumerate()]
    assert mp.READER_THREAD_NAME not in alive


def test_full_queue_drops_oldest_and_reports_it(caplog) -> None:
    async def scenario() -> mp.MicPump:
        loop = asyncio.get_running_loop()
        pump = mp.MicPump(lambda: None, loop, maxsize=2)
        for i in range(5):
            pump._deliver(i)
        assert [await pump.get(0.01) for _ in range(2)] == [3, 4]
        assert await pump.get(0.01) is None
        return pump

    with caplog.at_level(logging.WARNING, logger=mp.log.name):
        pump = asyncio.run(scenario())
    assert pump.dropped == 3
    assert any("dropped" in r.getMessage() for r in caplog.records)


def test_reader_errors_are_logged_not_swallowed(caplog, monkeypatch) -> None:
    monkeypatch.setattr(mp, "_ERROR_BACKOFF_S", 0.01)  # keep slow CPUs in budget
    stream = _stream(_BlockingMedia(fail_first=2))
    with caplog.at_level(logging.ERROR, logger=mp.log.name):
        asyncio.run(_count_loop_turns(mp.nonblocking_record_loop, stream, 0.5))
    assert any("mic pull failed" in r.getMessage() for r in caplog.records)
    assert len(stream.handler.frames) >= 3


def test_install_swaps_record_loop_and_remove_restores_it() -> None:
    async def original(self) -> None:  # pragma: no cover - identity only
        return None

    console = types.SimpleNamespace(
        LocalStream=type("LocalStream", (), {"record_loop": original}))
    token = mp.install_nonblocking_mic(console)
    assert console.LocalStream.record_loop is mp.nonblocking_record_loop
    mp.remove_nonblocking_mic(token)
    assert console.LocalStream.record_loop is original
    mp.remove_nonblocking_mic(None)  # no-op


def test_install_without_localstream_fails_loudly() -> None:
    with pytest.raises(AttributeError):
        mp.install_nonblocking_mic(types.SimpleNamespace())
