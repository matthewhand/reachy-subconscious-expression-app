"""The mic track Opus-encodes inline instead of via aiortc's executor (#204).

Live pacing stats (#203) on the robot: recv() ran 200+ ms late every few
seconds and the track sent 4.1-4.8 s of every 5 s of mic audio; the loop
itself overslept at most ~17 ms but the recv -> executor encode -> send
gap averaged 14-20 ms of the 20 ms frame budget. The encode itself is
~1.3 ms; the rest is GIL handoffs to and from the default executor in a
busy process. Returning pre-encoded Opus packets lets aiortc skip the
executor (it calls ``encoder.pack``) and keeps the cycle inside budget.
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
    assert "encode mean 3.0 ms max 4 ms" in msg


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
async def test_aiortc_loopback_delivers_the_tone(monkeypatch):
    """Real aiortc sender: pre-encoded packets arrive and decode to audio."""
    import aioice.ice
    from aiortc import RTCConfiguration, RTCPeerConnection

    # The two peers share this process's loopback. No STUN service or other
    # interface is needed, including when pytest runs in a network namespace.
    monkeypatch.setattr(aioice.ice, "get_host_addresses",
                        lambda use_ipv4, use_ipv6: ["127.0.0.1"] if use_ipv4 else [])
    rtc_config = RTCConfiguration(iceServers=[])

    q: asyncio.Queue[bytes] = asyncio.Queue()
    track = pc._new_mic_track(q)
    a, b = RTCPeerConnection(rtc_config), RTCPeerConnection(rtc_config)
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
        await a.close()
        await b.close()
