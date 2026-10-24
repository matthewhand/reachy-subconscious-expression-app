"""Mock Pipecat runner: /status, /start, /api/offer (+PATCH)."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from reachy_subconscious_expression_app.conversation import pipecat_mock as mock


@pytest.fixture
async def client():
    transport = ASGITransport(app=mock.create_app())
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest.mark.asyncio
async def test_status_webrtc_only(client):
    r = await client.get("/status")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ready"
    assert body["transports"] == ["webrtc"]


@pytest.mark.asyncio
async def test_start_webrtc_returns_session_id(client):
    r = await client.post("/start", json={
        "transport": "webrtc",
        "body": {"voice_mode": "pipecat_fast", "persona": "okay_nabu"},
    })
    assert r.status_code == 200
    body = r.json()
    assert body.get("sessionId")
    assert "iceConfig" not in body or body["iceConfig"] in (None, {})


@pytest.mark.asyncio
async def test_start_websocket_is_400(client):
    r = await client.post("/start", json={"transport": "websocket", "body": {}})
    assert r.status_code == 400
    assert "webrtc" in r.text.lower()


@pytest.mark.asyncio
async def test_offer_and_patch_roundtrip(client):
    pytest.importorskip("aiortc")
    from aiortc import RTCPeerConnection

    started = (await client.post("/start", json={"transport": "webrtc", "body": {}})).json()
    session_id = started["sessionId"]

    pc = RTCPeerConnection()
    try:
        pc.addTransceiver("audio", direction="sendrecv")
        offer = await pc.createOffer()
        await pc.setLocalDescription(offer)
        r = await client.post(
            f"/sessions/{session_id}/api/offer",
            json={
                "sdp": pc.localDescription.sdp,
                "type": "offer",
                "request_data": {"voice_mode": "pipecat_fast"},
            },
        )
        assert r.status_code == 200
        ans = r.json()
        assert ans.get("sdp")
        assert ans.get("type") == "answer"
        assert ans.get("pc_id")

        patch = await client.patch(
            "/api/offer", json={"pc_id": ans["pc_id"], "candidates": []},
        )
        assert patch.status_code == 200
        assert patch.json().get("status") == "success"
    finally:
        await pc.close()


@pytest.mark.asyncio
async def test_direct_api_offer_works(client):
    pytest.importorskip("aiortc")
    from aiortc import RTCPeerConnection

    pc = RTCPeerConnection()
    try:
        pc.addTransceiver("audio", direction="sendrecv")
        offer = await pc.createOffer()
        await pc.setLocalDescription(offer)
        r = await client.post(
            "/api/offer",
            json={"sdp": pc.localDescription.sdp, "type": "offer"},
        )
        assert r.status_code == 200
        assert r.json().get("type") == "answer"
    finally:
        await pc.close()
