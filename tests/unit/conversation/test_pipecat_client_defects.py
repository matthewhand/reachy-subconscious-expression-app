"""Defect sweep: trickle ICE, ready semantics, re-entry, fail-loud paths.

Each test names one defect. Fixtures stay free of live LAN endpoints,
device home paths, and secrets. Runner URLs use the same placeholder host
as the rest of the Pipecat suite.
"""

from __future__ import annotations

import logging
import time
from types import SimpleNamespace

import pytest

from reachy_subconscious_expression_app.conversation import pipecat_client as pc
from reachy_subconscious_expression_app.conversation import voice_mode as vm
from reachy_subconscious_expression_app.core import processing_scope as ps
from reachy_subconscious_expression_app.core import user_settings as us

from tests.unit.conversation.test_pipecat_client import (
    APPLICATION_MLINE,
    _FakeChannel,
    _OfferPC,
    _Resp,
    _wait_ready,
)

# RFC 5737 documentation address — not a live endpoint.
_DOC_HOST_CAND = "candidate:2 1 UDP 2130706430 192.0.2.1 9 typ host"
_PLACEHOLDER_URL = "http://pipecat-host.lan:8186"


class _RecordingHTTP:
    def __init__(self, *, patch_status=200, start_payload=None, patch_bodies=None):
        self.calls: list[tuple[str, str, dict]] = []
        self.patch_bodies = patch_bodies if patch_bodies is not None else []
        self.patch_status = patch_status
        self.start_payload = start_payload or {"sessionId": "sess-1"}
        self._offers = 0

    def __call__(self, *a, **k):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, url, **k):
        self.calls.append(("GET", str(url), {}))
        return _Resp(200, {"status": "ready", "transports": ["webrtc"]})

    async def post(self, url, **k):
        body = k.get("json") or {}
        self.calls.append(("POST", str(url), body))
        if str(url).endswith("/start"):
            return _Resp(200, self.start_payload)
        self._offers += 1
        return _Resp(200, {
            "sdp": body.get("sdp") or "v=0",
            "type": "answer",
            "pc_id": f"pc-{self._offers}",
        })

    async def patch(self, url, **k):
        body = k.get("json") or {}
        self.calls.append(("PATCH", str(url), body))
        snap = {
            "pc_id": body.get("pc_id"),
            "candidates": [dict(c) for c in (body.get("candidates") or [])],
        }
        self.patch_bodies.append(snap)
        return _Resp(self.patch_status, {"status": "success" if self.patch_status == 200 else "error"})


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "us.json"))
    monkeypatch.delenv(vm.ENABLE_ENV, raising=False)
    monkeypatch.delenv(vm.URL_ENV, raising=False)
    monkeypatch.delenv("REACHY_PROCESSING_SCOPE", raising=False)
    monkeypatch.delenv("REACHY_PIPECAT_LAN_ONLY", raising=False)
    monkeypatch.delenv("REACHY_PIPECAT_ALLOW_CLOUD", raising=False)
    monkeypatch.delenv("REACHY_PIPECAT_READY_TIMEOUT_S", raising=False)
    monkeypatch.delenv("REACHY_PIPECAT_RECONNECT", raising=False)
    monkeypatch.delenv("REACHY_PIPECAT_RECONNECT_BACKOFF_S", raising=False)
    us._cache["key"] = None
    us._cache["data"] = {}
    pc.reset_for_tests()
    yield
    pc.reset_for_tests()
    us._cache["key"] = None
    us._cache["data"] = {}


def _enable_lan(monkeypatch):
    monkeypatch.setenv(vm.ENABLE_ENV, "1")
    monkeypatch.setenv(vm.URL_ENV, _PLACEHOLDER_URL)
    monkeypatch.setenv("REACHY_PIPECAT_LAN_ONLY", "1")
    ps.set_scope("lan")


def _wire_handshake(monkeypatch, http, peer):
    monkeypatch.setattr(pc.httpx, "AsyncClient", http)
    monkeypatch.setattr(pc, "_new_peer_connection", lambda ice=None: peer)
    monkeypatch.setattr(pc, "_new_mic_track", lambda q: object())
    monkeypatch.setattr(pc, "aiortc_available", lambda: True)


def test_ice_candidate_dict_matches_smallwebrtc_patch_fields():
    """PATCH items must be {candidate, sdp_mid, sdp_mline_index} with required types.

    Pipecat IceCandidate is a dataclass(str, str, int). None / missing mid
    422s the runner. candidate_from_sdp wants the SDP form without a
    'candidate:' prefix.
    """
    raw = type("C", (), {
        "candidate": "candidate:1 1 UDP 2130706431 192.0.2.1 9 typ host",
        "sdpMid": None,
        "sdpMLineIndex": None,
    })()
    payload = pc.ice_candidate_dict(raw)
    assert payload is not None
    assert set(payload) == {"candidate", "sdp_mid", "sdp_mline_index"}
    assert isinstance(payload["sdp_mid"], str) and payload["sdp_mid"]
    assert isinstance(payload["sdp_mline_index"], int)
    assert not str(payload["candidate"]).lower().startswith("candidate:")
    assert "192.0.2.1" in str(payload["candidate"])
    assert "typ host" in str(payload["candidate"])


def test_ice_candidate_dict_builds_sdp_from_aiortc_fields():
    """aiortc RTCIceCandidate has foundation/ip/port, not always .candidate."""
    raw = type("C", (), {
        "foundation": "1",
        "component": 1,
        "protocol": "udp",
        "priority": 2130706431,
        "ip": "192.0.2.1",
        "port": 9,
        "type": "host",
        "sdpMid": "0",
        "sdpMLineIndex": 0,
    })()
    payload = pc.ice_candidate_dict(raw)
    assert payload is not None
    assert payload["sdp_mid"] == "0"
    assert payload["sdp_mline_index"] == 0
    line = payload["candidate"]
    assert line.startswith("1 1")
    assert "192.0.2.1" in line
    assert "typ host" in line


def test_end_of_candidates_marker_is_empty_candidate_not_dropped():
    """RFC 8840 / Pipecat: None → {candidate: ''}. The session must not PATCH
    that marker in the same batch as real candidates (1.14.0 500s).
    """
    marker = pc.ice_candidate_dict(None)
    assert marker == {"candidate": "", "sdp_mid": "0", "sdp_mline_index": 0}
    assert pc.is_end_of_candidates(marker) is True
    assert pc.is_end_of_candidates({"candidate": "1 1 UDP 1 192.0.2.1 9 typ host"}) is False


def test_new_peer_connection_is_host_only_without_ice_config(monkeypatch):
    """aiortc treats iceServers=None as Google STUN. We must pass []."""
    seen: list[object] = []

    class _Cfg:
        def __init__(self, iceServers=None, **k):
            self.iceServers = iceServers

    class _FakePC:
        def __init__(self, config=None):
            seen.append(config)

    monkeypatch.setattr(pc, "RTCConfiguration", _Cfg, raising=False)
    import reachy_subconscious_expression_app.conversation.pipecat_client as mod

    def _new(ice=None):
        from aiortc import RTCConfiguration, RTCPeerConnection  # noqa: F401
        cfg = _Cfg(iceServers=[] if not ice else [_Cfg(iceServers=ice)])
        # Call the real helper after we intercept constructors.
        return object()

    captured: list[object] = []

    class _RTCConfiguration:
        def __init__(self, iceServers=None, **k):
            self.iceServers = iceServers
            captured.append(self)

    class _RTCPeerConnection:
        def __init__(self, config=None):
            self.config = config

    import types
    fake_aiortc = types.SimpleNamespace(
        RTCConfiguration=_RTCConfiguration,
        RTCIceServer=lambda urls: SimpleNamespace(urls=urls),
        RTCPeerConnection=_RTCPeerConnection,
    )

    import sys
    monkeypatch.setitem(sys.modules, "aiortc", fake_aiortc)
    # Re-run helper with stubbed aiortc.
    pc_obj = pc._new_peer_connection()
    assert captured, "RTCConfiguration must be constructed"
    assert captured[0].iceServers == []


def test_ice_config_from_start_is_ignored_on_lan_without_allow_cloud():
    servers = pc.ice_servers_from_start({
        "sessionId": "s",
        "iceConfig": {"iceServers": [{"urls": "stun:stun.example.test:3478"}]},
    })
    assert servers == []


def test_ice_config_from_start_used_when_cloud_allowed(monkeypatch):
    monkeypatch.setenv("REACHY_PIPECAT_ALLOW_CLOUD", "1")
    ps.set_scope("lan")
    servers = pc.ice_servers_from_start({
        "iceConfig": {"iceServers": [{"urls": "stun:stun.example.test:3478"}]},
    })
    assert servers == ["stun:stun.example.test:3478"]


def test_should_trickle_ice_stops_once_connected_and_skips_end_marker():
    """Field: late PATCH / STUN after connect → aioice InvalidStateError."""
    real = pc.ice_candidate_dict(type("C", (), {
        "candidate": _DOC_HOST_CAND, "sdpMid": "0", "sdpMLineIndex": 0,
    })())
    assert pc.should_trickle_ice(real, ice_connected=False) is True
    assert pc.should_trickle_ice(real, ice_connected=True) is False
    assert pc.should_trickle_ice(pc.ice_candidate_dict(None), ice_connected=False) is False


@pytest.mark.asyncio
async def test_candidates_after_connected_are_not_patched(monkeypatch):
    _enable_lan(monkeypatch)
    patches: list[dict] = []
    http = _RecordingHTTP(patch_bodies=patches)
    peer = _OfferPC()
    _wire_handshake(monkeypatch, http, peer)

    client = pc.PipecatClient()
    await client.ensure_running()
    assert await _wait_ready(client)
    first_n = len(patches)
    handler = peer._handlers.get("icecandidate")
    handler(type("C", (), {
        "candidate": _DOC_HOST_CAND,
        "sdpMid": "0",
        "sdpMLineIndex": 0,
    })())
    import asyncio
    await asyncio.sleep(0.15)
    assert len(patches) == first_n
    await client.close()


@pytest.mark.asyncio
async def test_end_of_candidates_is_not_patched_with_real_candidates(monkeypatch):
    """Pipecat 1.14.0 500s if an empty candidate shares a PATCH batch."""
    _enable_lan(monkeypatch)
    patches: list[dict] = []
    http = _RecordingHTTP(patch_bodies=patches)
    peer = _OfferPC()
    _wire_handshake(monkeypatch, http, peer)

    client = pc.PipecatClient()
    await client.ensure_running()
    assert await _wait_ready(client)
    handler = peer._handlers.get("icecandidate")
    handler(type("C", (), {
        "candidate": _DOC_HOST_CAND,
        "sdpMid": "0",
        "sdpMLineIndex": 0,
    })())
    handler(None)
    import asyncio
    await asyncio.sleep(0.15)
    for body in patches:
        cands = body.get("candidates") or []
        has_empty = any(pc.is_end_of_candidates(c) for c in cands)
        has_real = any(not pc.is_end_of_candidates(c) and c.get("candidate") for c in cands)
        assert not (has_empty and has_real)
    await client.close()


@pytest.mark.asyncio
async def test_ice_patch_http_error_is_not_ready(monkeypatch):
    _enable_lan(monkeypatch)
    http = _RecordingHTTP(patch_status=404)
    peer = _OfferPC()
    _wire_handshake(monkeypatch, http, peer)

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


@pytest.mark.asyncio
async def test_ready_waits_for_peer_connection_connected(monkeypatch):
    """Ready must mean media can flow, not 'PATCH returned 200'."""
    _enable_lan(monkeypatch)

    class _Connecting(_OfferPC):
        def __init__(self):
            super().__init__()
            self.connectionState = "connecting"

        async def setRemoteDescription(self, desc):
            self.remoteDescription = desc

        def fire_connected(self):
            self.connectionState = "connected"
            handler = self._handlers.get("connectionstatechange")
            if handler is not None:
                maybe = handler()
                return maybe
            return None

    peer = _Connecting()
    _wire_handshake(monkeypatch, _RecordingHTTP(), peer)
    client = pc.PipecatClient()
    await client.ensure_running()
    import asyncio
    await asyncio.sleep(0.15)
    assert client.ready is False
    maybe = peer.fire_connected()
    if hasattr(maybe, "__await__"):
        await maybe
    assert await _wait_ready(client, ticks=80)
    await client.close()


@pytest.mark.asyncio
async def test_remote_answer_waits_for_local_description(monkeypatch):
    _enable_lan(monkeypatch)

    class _SlowLocal(_OfferPC):
        def __init__(self):
            super().__init__()
            self.local_done = False
            self.remote_during_local = False

        async def setLocalDescription(self, desc):
            self.localDescription = desc
            handler = self._handlers.get("icecandidate")
            if handler is not None:
                cand = type("C", (), {
                    "candidate": "candidate:1 1 UDP 2130706431 192.0.2.1 9 typ host",
                    "sdpMid": "0",
                    "sdpMLineIndex": 0,
                })()
                maybe = handler(cand)
                if hasattr(maybe, "__await__"):
                    await maybe
            import asyncio
            await asyncio.sleep(0.2)
            self.local_done = True

        async def setRemoteDescription(self, desc):
            if not self.local_done:
                self.remote_during_local = True
            self.remoteDescription = desc

    peer = _SlowLocal()
    _wire_handshake(monkeypatch, _RecordingHTTP(), peer)
    client = pc.PipecatClient()
    await client.ensure_running()
    assert await _wait_ready(client, ticks=80)
    leftover = getattr(peer, "_ice_gather_task", None)
    if leftover is not None and not leftover.done():
        import asyncio
        await leftover
    assert peer.local_done is True
    assert peer.remote_during_local is False
    await client.close()


@pytest.mark.asyncio
async def test_ready_does_not_wait_for_data_channel(monkeypatch):
    _enable_lan(monkeypatch)
    peer = _OfferPC()
    peer.channel.readyState = "connecting"
    _wire_handshake(monkeypatch, _RecordingHTTP(), peer)
    client = pc.PipecatClient()
    await client.ensure_running()
    assert await _wait_ready(client)
    assert client.ready is True
    assert peer.channel.readyState != "open"
    await client.close()


@pytest.mark.asyncio
async def test_mic_track_attach_failure_is_error_not_ready(monkeypatch, caplog):
    _enable_lan(monkeypatch)

    class _NoAudio(_OfferPC):
        def addTransceiver(self, *a, **k):
            raise RuntimeError("transceiver failed")

        def addTrack(self, *a, **k):
            raise RuntimeError("track failed")

    _wire_handshake(monkeypatch, _RecordingHTTP(), _NoAudio())
    client = pc.PipecatClient()
    with caplog.at_level(logging.ERROR, logger=pc.logger.name):
        await client.ensure_running()
        import asyncio
        for _ in range(50):
            if client.state == "disconnected":
                break
            await asyncio.sleep(0.01)
    assert client.ready is False
    assert client.state == "disconnected"
    assert "mic" in caplog.text.lower() or "audio" in caplog.text.lower()
    await client.close()


@pytest.mark.asyncio
async def test_stale_remote_track_does_not_close_new_session():
    class _DeadLater:
        async def recv(self):
            import asyncio
            await asyncio.sleep(0.05)
            raise RuntimeError("old track ended")

    client = pc.PipecatClient()
    client._closed = False
    client._ready = True
    client._set_state("connected")
    gen = client._begin_media_generation()
    import asyncio
    task = asyncio.create_task(client._consume_remote(_DeadLater(), generation=gen))
    client._begin_media_generation()
    client._closed = False
    client._ready = True
    client._set_state("connected")
    await task
    assert client.ready is True
    assert client._closed is False
    assert client.state == "connected"


@pytest.mark.asyncio
async def test_ensure_running_does_not_orphan_stop_event(monkeypatch):
    _enable_lan(monkeypatch)
    monkeypatch.setattr(pc, "aiortc_available", lambda: True)
    client = pc.PipecatClient(base_url=_PLACEHOLDER_URL)
    import asyncio
    client._closed = False
    old_stop = client._stop
    client._task = asyncio.get_running_loop().create_task(asyncio.sleep(30))
    await client.ensure_running()
    assert client._stop is old_stop
    client._task.cancel()
    try:
        await client._task
    except (asyncio.CancelledError, Exception):
        pass
    client._task = None
    await client.close()


@pytest.mark.asyncio
async def test_second_start_after_close_opens_new_session(monkeypatch):
    _enable_lan(monkeypatch)
    http = _RecordingHTTP()
    peers: list[_OfferPC] = []

    def _peer(ice=None):
        peer = _OfferPC()
        peers.append(peer)
        return peer

    monkeypatch.setattr(pc.httpx, "AsyncClient", http)
    monkeypatch.setattr(pc, "_new_peer_connection", _peer)
    monkeypatch.setattr(pc, "_new_mic_track", lambda q: object())
    monkeypatch.setattr(pc, "aiortc_available", lambda: True)

    client = pc.PipecatClient()
    await client.ensure_running()
    assert await _wait_ready(client)
    first_pc_id = client.pc_id
    await client.close()
    assert client.ready is False
    await client.ensure_running()
    assert await _wait_ready(client)
    assert len(peers) == 2
    starts = [c for c in http.calls if c[0] == "POST" and "/start" in c[1]]
    offers = [c for c in http.calls if c[0] == "POST" and "api/offer" in c[1]]
    assert len(starts) == 2
    assert len(offers) == 2
    assert first_pc_id == "pc-1"
    assert client.pc_id == "pc-2"
    assert client.pc_id != first_pc_id
    await client.close()


@pytest.mark.asyncio
async def test_wait_until_ready_returns_false_when_disconnected():
    client = pc.get_client()
    client._ready = False
    client._closed = True
    client._set_state("disconnected")
    t0 = time.monotonic()
    assert await pc.wait_until_ready(timeout=2.0) is False
    assert time.monotonic() - t0 < 0.4


@pytest.mark.asyncio
async def test_start_for_conversation_logs_error_on_failure(monkeypatch, caplog):
    _enable_lan(monkeypatch)

    async def boom():
        raise RuntimeError("handshake exploded")

    monkeypatch.setattr(pc.PipecatClient, "ensure_running", boom)
    with caplog.at_level(logging.ERROR, logger=pc.logger.name):
        await pc.start_for_conversation()
    assert "handshake exploded" in caplog.text or "start failed" in caplog.text.lower()
    assert any(r.levelno >= logging.ERROR for r in caplog.records)


def test_close_from_guardian_request_closes():
    client = pc.get_client()
    client._closed = False
    client._ready = True
    client._set_state("connected")
    pc.close_from_guardian()
    assert client.ready is False
    assert client._closed is True


def test_guardian_stop_request_closes_pipecat(monkeypatch):
    from reachy_subconscious_expression_app.guardian import orchestrator as orch

    closed: list[bool] = []
    monkeypatch.setattr(pc, "close_from_guardian", lambda: closed.append(True))

    g = SimpleNamespace()
    g.conscious = SimpleNamespace(stop=lambda: None)
    g._reachy = None
    g._pre_chat_volume = None
    g._chat_volume_gen = 0
    g._chat_volume_restore = lambda *a, **k: None
    orch.Guardian._stop_conversation(g, reason="test")
    assert closed == [True]


@pytest.mark.asyncio
async def test_ice_and_data_channel_state_changes_log_info(monkeypatch, caplog):
    _enable_lan(monkeypatch)
    peer = _OfferPC()
    _wire_handshake(monkeypatch, _RecordingHTTP(), peer)
    client = pc.PipecatClient()
    with caplog.at_level(logging.INFO, logger=pc.logger.name):
        await client.ensure_running()
        assert await _wait_ready(client)
        peer.channel.fire("open")
        handler = peer._handlers.get("connectionstatechange")
        if handler is not None:
            peer.connectionState = "connected"
            maybe = handler()
            if hasattr(maybe, "__await__"):
                await maybe
        handler = peer._handlers.get("iceconnectionstatechange")
        if handler is not None:
            peer.iceConnectionState = "completed"
            maybe = handler()
            if hasattr(maybe, "__await__"):
                await maybe
    text = caplog.text.lower()
    assert "connectionstate" in text or "connected" in text
    assert "data channel" in text
    await client.close()


@pytest.mark.asyncio
async def test_mic_recv_is_paced_to_real_time_without_blocking_on_queue():
    """aiortc does not pace recv(); an unpaced track sent ~5x real time."""
    pytest.importorskip("aiortc")
    import asyncio

    track = pc._new_mic_track(asyncio.Queue(maxsize=50))
    t0 = time.monotonic()
    frame = await asyncio.wait_for(track.next_frame(), timeout=0.05)
    assert time.monotonic() - t0 < 0.01
    assert int(getattr(frame, "samples", 0) or 0) == 960
    for _ in range(10):
        await asyncio.wait_for(track.next_frame(), timeout=0.1)
    elapsed = time.monotonic() - t0
    assert 0.18 <= elapsed < 0.4  # 10 more frames = 200 ms of audio


@pytest.mark.asyncio
async def test_mic_speech_is_not_interleaved_with_zero_padding():
    pytest.importorskip("aiortc")
    import asyncio
    import numpy as np

    q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=50)
    track = pc._new_mic_track(q)
    tone = np.full(480, 1000, dtype=np.int16).tobytes()  # 30 ms @ 16 kHz
    out = []
    for i in range(12):
        if i % 3 != 2:  # 2 chunks per 3 frames = real-time 30 ms chunks
            q.put_nowait(tone)
        frame = await track.next_frame()
        out.append(frame.to_ndarray().reshape(-1))
    voiced = [bool(np.all(f == 1000)) for f in out]
    silent = [bool(np.all(f == 0)) for f in out]
    assert all(v or s for v, s in zip(voiced, silent))  # never a half-padded frame
    first = voiced.index(True)
    assert all(voiced[first + 2:])  # after start-up slack, continuous speech


@pytest.mark.asyncio
async def test_note_drop_does_not_leave_session_user_closed():
    client = pc.PipecatClient()
    client._closed = False
    client._ready = True
    client._set_state("connected")
    client.note_drop("remote track ended")
    assert client.ready is False
    assert client._closed is False
    assert client.state == "disconnected"


@pytest.mark.asyncio
async def test_reconnect_after_drop_is_bounded(monkeypatch):
    client = pc.PipecatClient()
    client._closed = False
    calls = {"n": 0}

    async def boom():
        calls["n"] += 1
        return False

    client._restart_session = boom
    monkeypatch.setenv("REACHY_PIPECAT_RECONNECT", "2")
    monkeypatch.setenv("REACHY_PIPECAT_RECONNECT_BACKOFF_S", "0")
    assert await client.reconnect_after_drop() is False
    assert calls["n"] == 2


@pytest.mark.asyncio
async def test_reconnect_backoff_skips_sleep_on_first_attempt(monkeypatch):
    """Attempt 0 fires immediately; later attempts are exponential."""
    client = pc.PipecatClient()
    client._closed = False
    sleeps: list[float] = []

    async def fake_sleep(delay):
        sleeps.append(float(delay))

    async def boom():
        return False

    client._restart_session = boom
    monkeypatch.setattr(pc.asyncio, "sleep", fake_sleep)
    monkeypatch.setenv("REACHY_PIPECAT_RECONNECT", "3")
    monkeypatch.setenv("REACHY_PIPECAT_RECONNECT_BACKOFF_S", "0.4")
    assert await client.reconnect_after_drop() is False
    assert sleeps == [0.4, 0.8]


@pytest.mark.asyncio
async def test_connection_disconnected_notes_drop():
    client = pc.PipecatClient()
    client._closed = False
    client._ready = True
    client._set_state("connected")
    peer = _OfferPC()
    client._bind_peer_state_logs(peer)
    peer.connectionState = "disconnected"
    peer._handlers["connectionstatechange"]()
    assert client.ready is False
    assert client._closed is False
    assert client.state == "disconnected"


@pytest.mark.asyncio
async def test_ice_disconnected_notes_drop():
    client = pc.PipecatClient()
    client._closed = False
    client._ready = True
    client._set_state("connected")
    peer = _OfferPC()
    client._bind_peer_state_logs(peer)
    peer.iceConnectionState = "disconnected"
    peer._handlers["iceconnectionstatechange"]()
    assert client.ready is False
    assert client._closed is False
    assert client.state == "disconnected"


@pytest.mark.asyncio
async def test_initiated_close_does_not_classify_peer_closed_as_drop(caplog):
    """Boot/hang-up close fires ICE closed; that is not a media drop."""
    client = pc.PipecatClient()
    client._closed = False
    client._ready = True
    client._set_state("connected")
    peer = _OfferPC()
    client._bind_peer_state_logs(peer)
    client.request_close()
    with caplog.at_level(logging.INFO, logger=pc.logger.name):
        peer.connectionState = "closed"
        peer._handlers["connectionstatechange"]()
        peer.iceConnectionState = "closed"
        peer._handlers["iceconnectionstatechange"]()
    assert client._closed is True
    assert client.state == "closed"
    assert client.ready is False
    assert "media drop" not in caplog.text.lower()
    assert not any(
        r.levelno >= logging.ERROR and "media drop" in r.getMessage().lower()
        for r in caplog.records
    )
    text = caplog.text.lower()
    assert "close" in text
    assert any(r.levelno == logging.INFO for r in caplog.records)


@pytest.mark.asyncio
async def test_note_drop_is_ignored_after_local_close(caplog):
    client = pc.PipecatClient()
    client._closed = False
    client._ready = True
    client._set_state("connected")
    client.request_close()
    with caplog.at_level(logging.INFO, logger=pc.logger.name):
        client.note_drop("connectionState=closed")
    assert client.state == "closed"
    assert client._closed is True
    assert "media drop" not in caplog.text.lower()


@pytest.mark.asyncio
async def test_remote_closed_without_local_close_is_still_a_drop(caplog):
    client = pc.PipecatClient()
    client._closed = False
    client._ready = True
    client._set_state("connected")
    peer = _OfferPC()
    client._bind_peer_state_logs(peer)
    with caplog.at_level(logging.ERROR, logger=pc.logger.name):
        peer.connectionState = "closed"
        peer._handlers["connectionstatechange"]()
    assert client._closed is False
    assert client.state == "disconnected"
    assert "media drop" in caplog.text.lower()


def test_should_request_sleep_after_drop_writes_sleep_verb():
    from reachy_subconscious_expression_app.core import live_contracts as lc

    assert vm.request_sleep_after_pipecat_drop(reason="connection dropped") is True
    req = lc.guardian_request_file().read_text()
    assert req.split(":", 1)[0].strip() == lc.VERB_SLEEP


def test_emergency_close_stops_sender_without_touching_other_sender(monkeypatch):
    import asyncio
    from concurrent.futures import Future
    from reachy_subconscious_expression_app.conversation import pipecat_mic_thread

    client = pc.PipecatClient()
    sender = SimpleNamespace(stop=lambda timeout=0.0: stops.append(timeout),
                             thread_alive=lambda: False)
    other = object()
    stops = []
    monkeypatch.setattr(pipecat_mic_thread, "get_active", lambda: other)
    clears = []
    monkeypatch.setattr(pipecat_mic_thread, "set_active", clears.append)
    monkeypatch.setattr(client, "request_close", lambda: None)
    peer = SimpleNamespace(close=lambda: None)
    client._dc = peer
    task = SimpleNamespace(done=lambda: False, get_loop=lambda: SimpleNamespace(is_running=lambda: True))
    client._task = task
    client._mic_sender = sender
    scheduled = []

    def fake_schedule(coro, loop):
        scheduled.append(coro)
        outcome = Future()
        outcome.set_result(None)
        return outcome

    monkeypatch.setattr(asyncio, "run_coroutine_threadsafe", fake_schedule)
    try:
        client.force_close_from_guardian()
        assert stops and stops[0] <= 0.5
        assert client._mic_sender is None
        assert clears == []  # A different session owns the global sender.
        assert len(scheduled) == 1
    finally:
        for coroutine in scheduled:
            coroutine.close()


def test_emergency_close_skips_replacement_session(monkeypatch):
    import asyncio
    from concurrent.futures import Future

    client = pc.PipecatClient()
    old = SimpleNamespace(done=lambda: False, get_loop=lambda: SimpleNamespace(is_running=lambda: True))
    client._task = old
    client._mic_sender = None
    called = []

    async def fake_close():
        called.append(True)

    monkeypatch.setattr(client, "close", fake_close)
    monkeypatch.setattr(client, "request_close", lambda: None)
    scheduled = []

    def fake_schedule(coro, loop):
        scheduled.append(coro)
        outcome = Future()
        outcome.set_result(None)
        return outcome

    monkeypatch.setattr(asyncio, "run_coroutine_threadsafe", fake_schedule)
    client.force_close_from_guardian()
    assert len(scheduled) == 1
    client._task = object()  # A new connection took ownership before callback.
    asyncio.run(scheduled[0])
    assert called == []


def test_emergency_close_uses_one_shared_shutdown_budget(monkeypatch):
    import asyncio

    client = pc.PipecatClient()
    budgets = []
    sender = SimpleNamespace(
        stop=lambda timeout: budgets.append(("sender", timeout)),
        thread_alive=lambda: False,
    )
    client._mic_sender = sender
    client._task = SimpleNamespace(
        get_loop=lambda: SimpleNamespace(is_running=lambda: True),
    )
    monkeypatch.setattr(client, "request_close", lambda: None)
    monkeypatch.setattr(
        asyncio, "run_coroutine_threadsafe",
        lambda coroutine, loop: (
            scheduled.append(coroutine) or SimpleNamespace(
                result=lambda timeout: budgets.append(("loop", timeout))
            )
        ),
    )
    scheduled = []
    try:
        client.force_close_from_guardian()
        assert [kind for kind, _ in budgets] == ["sender", "loop"]
        assert budgets[0][1] <= 0.5
        assert 0 <= sum(value for _, value in budgets) <= 0.76
    finally:
        for coroutine in scheduled:
            coroutine.close()
