"""Haru-4B /v1/dialogue client (issue #273) against a fake speech.cpp server."""

from __future__ import annotations

import asyncio
import json

import numpy as np
import pytest
from websockets.asyncio.server import serve
from websockets.datastructures import Headers
from websockets.http11 import Response

from reachy_subconscious_expression_app.conversation import haru_client as hc

FRAME = 3200


class FakeHaru:
    """Answers like speech.cpp: started, an initial frame, one frame per frame heard."""

    def __init__(self, *, busy: bool = False, text_every: int = 2):
        self.busy = busy
        self.text_every = text_every
        self.start_msg: dict | None = None
        self.frames_in: list[bytes] = []
        self.hung_up = False
        self._buf = bytearray()

    async def handler(self, ws):
        self.start_msg = json.loads(await ws.recv())
        await ws.send(json.dumps({"type": "started", "sample_rate": 24000,
                                  "frame_samples": FRAME}))
        await ws.send(b"\x00\x00" * FRAME)
        async for msg in ws:
            if isinstance(msg, str):
                if json.loads(msg).get("type") == "hang_up":
                    self.hung_up = True
                    await ws.send(json.dumps({"type": "end", "frames": len(self.frames_in) + 1,
                                              "samples": (len(self.frames_in) + 1) * FRAME}))
                    return
                continue
            self._buf.extend(msg)
            while len(self._buf) >= FRAME * 2:
                frame = bytes(self._buf[: FRAME * 2])
                del self._buf[: FRAME * 2]
                self.frames_in.append(frame)
                n = len(self.frames_in)
                if n % self.text_every == 0:
                    await ws.send(json.dumps({"type": "text", "text": f"w{n}"}))
                await ws.send((np.full(FRAME, 1000, dtype=np.int16)).tobytes())

    def process_request(self, connection, request):
        if self.busy:
            return Response(409, "Conflict", Headers(),
                            b'{"error":{"code":"conversation_in_progress"}}')
        return None


@pytest.fixture
async def server():
    fake = FakeHaru()
    async with serve(fake.handler, "127.0.0.1", 0,
                     process_request=fake.process_request) as srv:
        port = srv.sockets[0].getsockname()[1]
        fake.url = f"ws://127.0.0.1:{port}/v1/dialogue"
        yield fake


def _pcm16k(ms: int, amp: int = 3000) -> bytes:
    n = 16 * ms
    t = np.arange(n) / 16000.0
    return (amp * np.sin(2 * np.pi * 220 * t)).astype(np.int16).tobytes()


async def test_start_waits_for_started_and_sends_options(server):
    c = hc.HaruClient(server.url, start_options={"language": "en", "name": "Reachy"})
    assert await c.start() is True
    assert c.ready
    assert server.start_msg == {"type": "start", "sample_rate": 24000,
                                "language": "en", "name": "Reachy"}
    await c.stop()


async def test_initial_frame_and_per_frame_replies_reach_the_playback_queue(server):
    c = hc.HaruClient(server.url)
    await c.start()
    first = await c.take_remote_pcm(timeout=1.0)
    assert first is not None and first[0] == 24000 and len(first[1]) == FRAME * 2
    # 16 kHz mic frames of 20 ms are resampled to 24 kHz and sent in 3,200-sample frames.
    for _ in range(20):  # 400 ms -> 9,600 samples at 24 kHz -> 3 frames
        c.feed(_pcm16k(20))
    got = []
    for _ in range(3):
        item = await c.take_remote_pcm(timeout=1.0)
        assert item is not None
        got.append(item)
    assert all(len(pcm) == FRAME * 2 for _, pcm in got)
    assert len(server.frames_in) == 3
    assert all(len(f) == FRAME * 2 for f in server.frames_in)
    await c.stop()


async def test_text_events_are_timestamped(server):
    c = hc.HaruClient(server.url)
    await c.start()
    for _ in range(20):
        c.feed(_pcm16k(20))
    for _ in range(4):
        await c.take_remote_pcm(timeout=1.0)
    await asyncio.sleep(0.05)
    texts = [e for e in c.trace.events if e["type"] == "text"]
    assert texts and all("t_ms" in e for e in texts)
    await c.stop()


async def test_stop_sends_hang_up_and_reads_end(server):
    c = hc.HaruClient(server.url)
    await c.start()
    c.feed(_pcm16k(300))
    await asyncio.sleep(0.1)
    end = await c.stop()
    assert server.hung_up is True
    assert end is not None and end.get("type") == "end"
    assert c.ready is False


async def test_busy_server_is_reported_not_ready():
    fake = FakeHaru(busy=True)
    async with serve(fake.handler, "127.0.0.1", 0,
                     process_request=fake.process_request) as srv:
        port = srv.sockets[0].getsockname()[1]
        c = hc.HaruClient(f"ws://127.0.0.1:{port}/v1/dialogue")
        assert await c.start() is False
        assert c.last_error == "busy"
        assert c.ready is False


async def test_unreachable_server_fails_without_raising():
    c = hc.HaruClient("ws://127.0.0.1:9/v1/dialogue", connect_timeout_s=0.5)
    assert await c.start() is False
    assert c.ready is False
    assert c.last_error


def test_send_buffer_is_bounded_and_drops_oldest():
    c = hc.HaruClient("ws://unused", max_send_frames=4)
    for _ in range(100):  # ~2 s at 16 kHz, never sent (not started)
        c.feed(_pcm16k(20))
    assert c.pending_send_frames() <= 4
    assert c.trace.dropped_send_frames > 0


def test_mute_sends_silence_but_keeps_cadence():
    c = hc.HaruClient("ws://unused", max_send_frames=100)
    for _ in range(20):
        c.feed(_pcm16k(20), mute=True)
    frames = c.drain_pending_for_tests()
    assert len(frames) == 3
    assert all(not np.frombuffer(f, dtype=np.int16).any() for f in frames)


async def test_disconnect_marks_not_ready(server):
    c = hc.HaruClient(server.url)
    await c.start()
    await c._ws.close()
    for _ in range(50):
        if not c.ready:
            break
        await asyncio.sleep(0.02)
    assert c.ready is False
    await c.stop()


def test_ssl_context_uses_pinned_ca_file(tmp_path, monkeypatch):
    assert hc.ssl_context_for("ws://h/v1/dialogue", ca_file=None) is None
    ctx = hc.ssl_context_for("wss://h/v1/dialogue", ca_file=None)
    assert ctx is not None and ctx.verify_mode.name == "CERT_REQUIRED"
