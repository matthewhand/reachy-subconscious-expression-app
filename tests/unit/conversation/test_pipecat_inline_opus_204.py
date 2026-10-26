"""The mic track Opus-encodes on its own thread, pipelined (#204).

Live pacing stats (#203) on the robot: recv() ran 200+ ms late every few
seconds and the track sent 4.1-4.8 s of every 5 s of mic audio; the loop
itself overslept at most ~17 ms but the recv -> executor encode -> send
gap averaged 14-20 ms of the 20 ms frame budget. The encode itself is
~1.3 ms; the rest is GIL handoffs to and from the default executor in a
busy process, paid serially per frame. Encoding inline on the event loop
fixed throughput but delayed ICE consent replies by up to 9.5 s (the loop
spent ~30% of its time in libopus) and the server dropped the session at
~58 s. So the track paces frames on the loop, encodes them on a dedicated
thread without waiting, and hands aiortc pre-encoded Opus packets
(aiortc then calls ``encoder.pack`` and skips its executor).
"""

from __future__ import annotations

import asyncio
import fractions

import numpy as np
import pytest

from reachy_subconscious_expression_app.conversation import pipecat_client as pc


def _tone(n: int, amp: int = 6000) -> bytes:
    t = np.arange(n) / 16000.0
    return (np.sin(2 * np.pi * 440 * t) * amp).astype(np.int16).tobytes()


@pytest.mark.asyncio
async def test_recv_returns_paced_opus_packets():
    from av import Packet

    q: asyncio.Queue[bytes] = asyncio.Queue()
    track = pc._new_mic_track(q)
    pts = []
    for _ in range(5):
        q.put_nowait(_tone(320))
        pkt = await track.recv()
        assert isinstance(pkt, Packet), type(pkt)
        assert pkt.time_base == fractions.Fraction(1, pc.MIC_RATE)
        assert bytes(pkt)
        pts.append(pkt.pts)
    assert pts == sorted(pts) and len(set(pts)) == len(pts)
    assert all(b - a == pc.MIC_FRAME for a, b in zip(pts, pts[1:])), pts
    track.stop()


@pytest.mark.asyncio
async def test_next_frame_still_yields_pcm():
    from av import AudioFrame

    q: asyncio.Queue[bytes] = asyncio.Queue()
    track = pc._new_mic_track(q)
    q.put_nowait(_tone(320))
    frame = await track.next_frame()
    assert isinstance(frame, AudioFrame)
    assert frame.samples == pc.MIC_FRAME


def test_report_includes_inline_encode_time():
    st = pc.MicPacingStats(0.0)
    st.note_encode(0.002)
    st.note_encode(0.004)
    msg = st.maybe_report(pc.MIC_PACING_LOG_S)
    assert "encode latency mean 3.0 ms max 4 ms" in msg


def test_prefer_opus_restricts_codecs_and_fails_closed():
    class _Tr:
        def __init__(self):
            self.prefs = None

        def setCodecPreferences(self, codecs):
            self.prefs = codecs

    tr = _Tr()
    pc.prefer_opus(tr)
    assert tr.prefs and all(c.mimeType.lower() == "audio/opus" for c in tr.prefs)

    class _NoPrefs:
        pass

    with pytest.raises(RuntimeError):
        pc.prefer_opus(_NoPrefs())


@pytest.mark.asyncio
async def test_aiortc_loopback_delivers_the_tone():
    """Real aiortc sender: pre-encoded packets arrive and decode to audio."""
    from aiortc import RTCPeerConnection

    q: asyncio.Queue[bytes] = asyncio.Queue()
    track = pc._new_mic_track(q)
    a, b = RTCPeerConnection(), RTCPeerConnection()
    got = asyncio.get_running_loop().create_future()

    @b.on("track")
    def _on(t):
        if not got.done():
            got.set_result(t)

    try:
        tr = a.addTransceiver(track, direction="sendrecv")
        pc.prefer_opus(tr)
        b.addTransceiver("audio", direction="sendrecv")
        await a.setLocalDescription(await a.createOffer())
        await b.setRemoteDescription(a.localDescription)
        await b.setLocalDescription(await b.createAnswer())
        await a.setRemoteDescription(b.localDescription)
        remote = await asyncio.wait_for(got, 10)

        async def feed():
            while True:
                q.put_nowait(_tone(320))
                await asyncio.sleep(0.02)

        feeder = asyncio.create_task(feed())
        try:
            peak = 0
            for _ in range(60):
                fr = await asyncio.wait_for(remote.recv(), 10)
                peak = max(peak, int(np.abs(fr.to_ndarray()).max()))
            assert peak > 1000, peak
        finally:
            feeder.cancel()
    finally:
        track.stop()
        await a.close()
        await b.close()


@pytest.mark.asyncio
async def test_pacing_does_not_wait_for_a_slow_encode(monkeypatch):
    """A 150 ms encode stall must not stall the 20 ms pacing clock."""
    import threading
    import time

    from aiortc.codecs.opus import OpusEncoder

    real = OpusEncoder()
    calls = []

    class _Slow:
        def encode(self, frame, force_keyframe=False):
            calls.append(threading.current_thread().name)
            if len(calls) == 1:
                time.sleep(0.15)
            return real.encode(frame)

    monkeypatch.setattr(pc, "_new_opus_encoder", lambda: _Slow())
    q: asyncio.Queue[bytes] = asyncio.Queue()
    track = pc._new_mic_track(q)
    try:
        await asyncio.wait_for(track.recv(), 2)
        # The pacer kept making frames while the first encode slept.
        assert track.frames_paced >= 6, track.frames_paced
        assert all(n != threading.current_thread().name for n in calls)
    finally:
        track.stop()


@pytest.mark.asyncio
async def test_stop_ends_the_pacer_and_recv_raises():
    from aiortc.mediastreams import MediaStreamError

    q: asyncio.Queue[bytes] = asyncio.Queue()
    track = pc._new_mic_track(q)
    await track.recv()
    track.stop()
    await asyncio.sleep(0.05)
    assert track.pacer_done
    with pytest.raises(MediaStreamError):
        await track.recv()


@pytest.mark.asyncio
async def test_encoder_failure_surfaces_in_recv(monkeypatch):
    class _Boom:
        def encode(self, frame, force_keyframe=False):
            raise ValueError("libopus broke")

    monkeypatch.setattr(pc, "_new_opus_encoder", lambda: _Boom())
    q: asyncio.Queue[bytes] = asyncio.Queue()
    track = pc._new_mic_track(q)
    try:
        with pytest.raises(ValueError, match="libopus broke"):
            await asyncio.wait_for(track.recv(), 2)
    finally:
        track.stop()
