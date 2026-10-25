"""Pipecat adapter: off by default, SmallWebRTC handshake, scope guard."""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.conversation import pipecat_client as pc
from reachy_subconscious_expression_app.conversation import voice_mode as vm
from reachy_subconscious_expression_app.core import processing_scope as ps
from reachy_subconscious_expression_app.core import user_settings as us


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "us.json"))
    monkeypatch.delenv(vm.ENABLE_ENV, raising=False)
    monkeypatch.delenv(vm.URL_ENV, raising=False)
    monkeypatch.delenv("REACHY_PROCESSING_SCOPE", raising=False)
    monkeypatch.delenv("REACHY_PIPECAT_LAN_ONLY", raising=False)
    monkeypatch.delenv("REACHY_PIPECAT_ALLOW_CLOUD", raising=False)
    monkeypatch.delenv("REACHY_PIPECAT_READY_TIMEOUT_S", raising=False)
    us._cache["key"] = None
    us._cache["data"] = {}
    pc.reset_for_tests()
    yield
    pc.reset_for_tests()
    us._cache["key"] = None
    us._cache["data"] = {}


def test_unset_env_is_off_no_behaviour():
    assert pc.enabled() is False
    pc.feed(b"\x00" * 640)
    assert pc.get_client().ready is False


def test_enabled_requires_flag_url_scope_and_lan_only(monkeypatch):
    monkeypatch.setenv(vm.URL_ENV, "http://pipecat-host.lan:8186")
    assert pc.enabled() is False
    monkeypatch.setenv(vm.ENABLE_ENV, "1")
    ps.set_scope("lan")
    assert pc.enabled() is False
    monkeypatch.setenv("REACHY_PIPECAT_LAN_ONLY", "1")
    assert pc.enabled() is True
    ps.set_scope("device")
    assert pc.enabled() is False


def test_session_body_carries_mode_and_persona():
    body = pc.session_options(voice_mode="pipecat_fast", persona="okay_nabu")
    assert body["voice_mode"] == "pipecat_fast"
    assert body["persona"] == "okay_nabu"


@pytest.mark.asyncio
async def test_start_is_noop_when_disabled():
    await pc.start_for_conversation()
    assert pc.get_client().ready is False
    assert pc.get_client().state in ("closed", "disabled")


def test_ready_timeout_defaults_to_five_seconds(monkeypatch):
    assert pc.ready_timeout_s() == 5.0
    monkeypatch.setenv("REACHY_PIPECAT_READY_TIMEOUT_S", "2.5")
    assert pc.ready_timeout_s() == 2.5
    monkeypatch.setenv("REACHY_PIPECAT_READY_TIMEOUT_S", "nope")
    assert pc.ready_timeout_s() == 5.0
    monkeypatch.setenv("REACHY_PIPECAT_READY_TIMEOUT_S", "-1")
    assert pc.ready_timeout_s() == 0.0


@pytest.mark.asyncio
async def test_negative_timeout_means_no_wait():
    import time
    t0 = time.monotonic()
    assert await pc.wait_until_ready(timeout=-1) is False
    assert time.monotonic() - t0 < 0.2


@pytest.mark.asyncio
async def test_wait_until_ready_returns_true_when_client_becomes_ready(monkeypatch):
    import asyncio

    client = pc.get_client()

    async def later():
        await asyncio.sleep(0.05)
        client._ready = True
        client._closed = False

    asyncio.get_running_loop().create_task(later())
    assert await pc.wait_until_ready(timeout=0.5) is True


@pytest.mark.asyncio
async def test_wait_until_ready_times_out_when_never_ready(monkeypatch):
    monkeypatch.setenv("REACHY_PIPECAT_READY_TIMEOUT_S", "0.05")
    assert await pc.wait_until_ready() is False


@pytest.mark.asyncio
async def test_handshake_uses_status_start_offer(monkeypatch):
    """HTTP sequence against a fake runner — no live media required."""
    monkeypatch.setenv(vm.ENABLE_ENV, "1")
    monkeypatch.setenv(vm.URL_ENV, "http://pipecat-host.lan:8186")
    monkeypatch.setenv("REACHY_PIPECAT_LAN_ONLY", "1")
    ps.set_scope("lan")

    calls: list[tuple[str, str]] = []

    class _Resp:
        def __init__(self, status, payload):
            self.status_code = status
            self._payload = payload
            self.text = str(payload)

        def json(self):
            return self._payload

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(self.text)

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, **k):
            calls.append(("GET", url))
            return _Resp(200, {"status": "ready", "transports": ["webrtc"]})

        async def post(self, url, **k):
            calls.append(("POST", url))
            if url.endswith("/start"):
                body = k.get("json") or {}
                assert body.get("transport") == "webrtc"
                assert "body" in body
                return _Resp(200, {"sessionId": "sess-1"})
            if url.endswith("/api/offer"):
                payload = k.get("json") or {}
                assert payload.get("type") == "offer"
                assert payload.get("sdp")
                return _Resp(200, {"sdp": payload["sdp"], "type": "answer", "pc_id": "pc-1"})
            return _Resp(404, {})

        async def patch(self, url, **k):
            calls.append(("PATCH", url))
            return _Resp(200, {"status": "success"})

    monkeypatch.setattr(pc.httpx, "AsyncClient", _Client)

    created = {}

    class _FakePC:
        def __init__(self):
            self.localDescription = type("D", (), {"sdp": "v=0", "type": "offer"})()
            self._handlers = {}

        def addTransceiver(self, *a, **k):
            return None

        def addTrack(self, *a, **k):
            return None

        def on(self, name):
            def deco(fn):
                self._handlers[name] = fn
                return fn
            return deco

        async def createOffer(self):
            return self.localDescription

        async def setLocalDescription(self, desc):
            self.localDescription = desc

        async def setRemoteDescription(self, desc):
            self.remoteDescription = desc

        async def close(self):
            return None

    monkeypatch.setattr(pc, "_new_peer_connection", lambda ice=None: _FakePC())
    monkeypatch.setattr(pc, "_new_mic_track", lambda q: object())
    monkeypatch.setattr(pc, "aiortc_available", lambda: True)

    client = pc.PipecatClient()
    await client.ensure_running()
    for _ in range(50):
        if client.ready:
            break
        import asyncio
        await asyncio.sleep(0.01)
    assert client.ready
    methods = [m for m, _ in calls]
    assert methods[0] == "GET"
    assert "POST" in methods
    assert any(u.endswith("/start") for _, u in calls)
    assert any(u.endswith("/api/offer") for _, u in calls)
    await client.close()


@pytest.mark.asyncio
async def test_ensure_running_without_aiortc_drops_leftover_pc(monkeypatch):
    monkeypatch.setenv(vm.ENABLE_ENV, "1")
    monkeypatch.setenv(vm.URL_ENV, "http://pipecat-host.lan:8186")
    monkeypatch.setenv("REACHY_PIPECAT_LAN_ONLY", "1")
    ps.set_scope("lan")
    monkeypatch.setattr(pc, "aiortc_available", lambda: False)

    class _Leftover:
        def __init__(self):
            self.closed = False

        async def close(self):
            self.closed = True

    leftover = _Leftover()
    client = pc.PipecatClient()
    client._pc = leftover
    await client.ensure_running()
    assert client.state == "disabled"
    assert client.ready is False
    assert client._pc is None
    assert leftover.closed is True


@pytest.mark.asyncio
async def test_handshake_without_remote_sdp_is_not_ready(monkeypatch):
    monkeypatch.setenv(vm.ENABLE_ENV, "1")
    monkeypatch.setenv(vm.URL_ENV, "http://pipecat-host.lan:8186")
    monkeypatch.setenv("REACHY_PIPECAT_LAN_ONLY", "1")
    ps.set_scope("lan")

    class _Resp:
        def __init__(self, status, payload):
            self.status_code = status
            self._payload = payload

        def json(self):
            return self._payload

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, **k):
            return _Resp(200, {"status": "ready", "transports": ["webrtc"]})

        async def post(self, url, **k):
            if url.endswith("/start"):
                return _Resp(200, {"sessionId": "sess-1"})
            return _Resp(200, {"type": "answer", "pc_id": "pc-1"})

        async def patch(self, url, **k):
            return _Resp(200, {"status": "success"})

    class _FakePC:
        def __init__(self):
            self.localDescription = type("D", (), {"sdp": "v=0", "type": "offer"})()

        def addTransceiver(self, *a, **k):
            return None

        def addTrack(self, *a, **k):
            return None

        async def createOffer(self):
            return self.localDescription

        async def setLocalDescription(self, desc):
            self.localDescription = desc

        async def setRemoteDescription(self, desc):
            raise AssertionError("must not apply an empty remote SDP")

        async def close(self):
            return None

    monkeypatch.setattr(pc.httpx, "AsyncClient", _Client)
    monkeypatch.setattr(pc, "_new_peer_connection", lambda ice=None: _FakePC())
    monkeypatch.setattr(pc, "_new_mic_track", lambda q: object())
    monkeypatch.setattr(pc, "aiortc_available", lambda: True)

    client = pc.PipecatClient()
    await client.ensure_running()
    import asyncio
    for _ in range(50):
        if client.state == "disconnected":
            break
        await asyncio.sleep(0.01)
    assert client.ready is False
    assert client.state == "disconnected"
    await client.close()


def test_mic_chunks_larger_than_960_are_not_truncated():
    """16 kHz frames longer than 20 ms must upsample fully, not clip to 960."""
    import numpy as np

    samples = np.arange(640, dtype=np.int16)  # 40 ms @ 16 kHz
    frames, leftover = pc.pcm16_16k_to_48k_frames(samples.tobytes())
    total = sum(int(f.size) for f in frames) + int(leftover.size)
    assert total == 640 * 3
    assert all(int(f.size) == 960 for f in frames)


@pytest.mark.asyncio
async def test_handshake_uses_one_audio_sender_and_sends_ice(monkeypatch):
    monkeypatch.setenv(vm.ENABLE_ENV, "1")
    monkeypatch.setenv(vm.URL_ENV, "http://pipecat-host.lan:8186")
    monkeypatch.setenv("REACHY_PIPECAT_LAN_ONLY", "1")
    ps.set_scope("lan")

    patch_bodies: list[dict] = []

    class _Resp:
        def __init__(self, status, payload):
            self.status_code = status
            self._payload = payload

        def json(self):
            return self._payload

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, **k):
            return _Resp(200, {"status": "ready", "transports": ["webrtc"]})

        async def post(self, url, **k):
            if str(url).endswith("/start"):
                return _Resp(200, {"sessionId": "sess-1"})
            return _Resp(200, {"sdp": "v=0", "type": "answer", "pc_id": "pc-1"})

        async def patch(self, url, **k):
            patch_bodies.append(k.get("json") or {})
            return _Resp(200, {"status": "success"})

    class _FakePC:
        def __init__(self):
            self.localDescription = type("D", (), {"sdp": "v=0", "type": "offer"})()
            self._handlers = {}
            self.track_calls = 0
            self.transceiver_calls = []

        def addTransceiver(self, *a, **k):
            self.transceiver_calls.append((a, k))
            return None

        def addTrack(self, *a, **k):
            self.track_calls += 1
            return None

        def on(self, name):
            def deco(fn):
                self._handlers[name] = fn
                return fn
            return deco

        async def createOffer(self):
            return self.localDescription

        async def setLocalDescription(self, desc):
            self.localDescription = desc
            handler = self._handlers.get("icecandidate")
            if handler is not None:
                cand = type("C", (), {
                    "candidate": "candidate:1 1 UDP 2130706431 127.0.0.1 9 typ host",
                    "sdpMid": "0",
                    "sdpMLineIndex": 0,
                })()
                maybe = handler(cand)
                if hasattr(maybe, "__await__"):
                    await maybe
                maybe = handler(None)
                if hasattr(maybe, "__await__"):
                    await maybe

        async def setRemoteDescription(self, desc):
            self.remoteDescription = desc

        async def close(self):
            return None

    fake = _FakePC()
    monkeypatch.setattr(pc.httpx, "AsyncClient", _Client)
    monkeypatch.setattr(pc, "_new_peer_connection", lambda ice=None: fake)
    monkeypatch.setattr(pc, "_new_mic_track", lambda q: object())
    monkeypatch.setattr(pc, "aiortc_available", lambda: True)

    client = pc.PipecatClient()
    await client.ensure_running()
    import asyncio
    for _ in range(50):
        if client.ready:
            break
        await asyncio.sleep(0.01)
    assert client.ready
    # One audio m-line: either addTrack *or* addTransceiver(track), not both.
    used_track = fake.track_calls > 0
    used_tr = bool(fake.transceiver_calls)
    assert used_track ^ used_tr or (
        used_tr and fake.track_calls == 0
    )
    assert not (fake.track_calls and fake.transceiver_calls)
    assert patch_bodies
    cands = patch_bodies[0].get("candidates") or []
    assert cands, "ICE PATCH must send gathered candidates, not []"
    assert cands[0].get("candidate")
    await client.close()


@pytest.mark.asyncio
async def test_remote_track_error_closes_client():
    class _DeadTrack:
        async def recv(self):
            raise RuntimeError("peer disconnected")

    client = pc.PipecatClient()
    client._closed = False
    client._ready = True
    client._set_state("connected")
    await client._consume_remote(_DeadTrack())
    assert client.ready is False
    assert client._closed is True
    assert client.state == "closed"


class _FakeLayout:
    def __init__(self, channels):
        self.channels = channels
        self.nb_channels = channels if isinstance(channels, int) else len(channels)


class _FakeFormat:
    def __init__(self, planar=False):
        self.is_planar = planar


class _FakeFrame:
    def __init__(self, arr, *, channels=1, planar=False, samples=None, rate=48000):
        import numpy as np
        self._arr = np.asarray(arr)
        self.layout = _FakeLayout(channels)
        self.format = _FakeFormat(planar)
        self.samples = samples if samples is not None else (
            self._arr.shape[-1] if self._arr.ndim else 0
        )
        self.sample_rate = rate

    def to_ndarray(self):
        return self._arr


def test_packed_stereo_frame_downmixes_to_960_mono():
    import numpy as np

    # Interleaved L/R, 960 samples/channel — the live Opus packed layout.
    left = np.arange(960, dtype=np.int16)
    right = (left + 10).astype(np.int16)
    packed = np.empty(1920, dtype=np.int16)
    packed[0::2] = left
    packed[1::2] = right
    frame = _FakeFrame(packed.reshape(1, -1), channels=2, planar=False, samples=960)
    mono = pc.remote_frame_to_mono_s16(frame)
    assert mono.shape == (960,)
    assert mono.dtype == np.int16
    np.testing.assert_allclose(mono, ((left.astype(np.int32) + right) // 2), atol=1)


def test_planar_stereo_frame_downmixes_to_960_mono():
    import numpy as np

    left = np.arange(960, dtype=np.int16)
    right = (left * 0).astype(np.int16)
    frame = _FakeFrame(np.stack([left, right]), channels=2, planar=True, samples=960)
    mono = pc.remote_frame_to_mono_s16(frame)
    assert mono.shape == (960,)
    np.testing.assert_allclose(mono, left // 2, atol=1)


def test_mono_frame_passes_through_960():
    import numpy as np

    src = np.arange(960, dtype=np.int16)
    frame = _FakeFrame(src.reshape(1, -1), channels=1, planar=False, samples=960)
    mono = pc.remote_frame_to_mono_s16(frame)
    assert mono.shape == (960,)
    np.testing.assert_array_equal(mono, src)


@pytest.mark.asyncio
async def test_consume_packed_stereo_queues_20ms_not_40ms():
    import numpy as np

    left = np.arange(960, dtype=np.int16)
    packed = np.empty(1920, dtype=np.int16)
    packed[0::2] = left
    packed[1::2] = left
    frame = _FakeFrame(packed.reshape(1, -1), channels=2, planar=False, samples=960)

    class _OneFrame:
        def __init__(self):
            self._done = False

        async def recv(self):
            if self._done:
                raise RuntimeError("done")
            self._done = True
            return frame

    client = pc.PipecatClient()
    client._closed = False
    client._ready = True
    await client._consume_remote(_OneFrame())
    item = await client.take_remote_pcm(timeout=0.2)
    assert item is not None
    sr, pcm = item
    assert sr == 48000
    assert len(pcm) // 2 == 960


@pytest.mark.asyncio
async def test_real_opus_roundtrip_is_960_samples_per_20ms():
    """Regression: aiortc Opus decode is packed stereo (1, 1920), not mono."""
    pytest.importorskip("aiortc")
    import numpy as np
    from av import AudioFrame
    from aiortc.codecs.opus import (
        SAMPLE_RATE,
        SAMPLES_PER_FRAME,
        OpusDecoder,
        OpusEncoder,
    )
    from aiortc.jitterbuffer import JitterFrame

    src = (np.arange(SAMPLES_PER_FRAME, dtype=np.int16) % 180)
    frame = AudioFrame.from_ndarray(src.reshape(1, -1), format="s16", layout="mono")
    frame.sample_rate = SAMPLE_RATE
    frame.pts = 0
    enc = OpusEncoder()
    payloads, ts = enc.encode(frame)
    if not payloads:
        payloads, ts = enc.encode(frame)
    assert payloads, "OpusEncoder produced no packet"
    dec = OpusDecoder()
    decoded = dec.decode(JitterFrame(data=payloads[0], timestamp=ts or 0))
    assert decoded
    raw = decoded[0].to_ndarray()
    assert raw.shape == (1, 1920)
    assert decoded[0].layout.name == "stereo"
    assert decoded[0].format.is_planar is False
    assert decoded[0].samples == 960
    mono = pc.remote_frame_to_mono_s16(decoded[0])
    assert mono.shape == (960,)
    assert int(decoded[0].sample_rate) == 48000
    duration_s = mono.size / 48000.0
    assert abs(duration_s - 0.02) < 1e-9
