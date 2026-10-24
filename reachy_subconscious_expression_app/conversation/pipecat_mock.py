"""Loopback Pipecat ``-t webrtc`` runner for tests and offline exercise.

Implements GET /status, POST /start, POST /api/offer, PATCH /api/offer
(and the /sessions/{id}/… aliases). Host ICE only — no STUN/TURN.
``aiortc`` is required for a real SDP answer.
"""

from __future__ import annotations

import logging
import uuid
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)

_SESSIONS: dict[str, dict[str, Any]] = {}
_PCS: dict[str, Any] = {}


def _webrtc_status() -> dict[str, Any]:
    return {"status": "ready", "transports": ["webrtc"]}


async def _sdp_answer(sdp: str, type_: str) -> dict[str, str]:
    try:
        from aiortc import RTCPeerConnection, RTCSessionDescription
    except ImportError as exc:
        raise HTTPException(status_code=503, detail="aiortc is not installed") from exc
    pc = RTCPeerConnection()
    await pc.setRemoteDescription(RTCSessionDescription(sdp=sdp, type=type_ or "offer"))
    answer = await pc.createAnswer()
    await pc.setLocalDescription(answer)
    pc_id = uuid.uuid4().hex
    _PCS[pc_id] = pc
    return {
        "sdp": pc.localDescription.sdp,
        "type": pc.localDescription.type,
        "pc_id": pc_id,
    }


async def _close_pcs() -> None:
    for pc in list(_PCS.values()):
        closer = getattr(pc, "close", None)
        if closer is None:
            continue
        try:
            result = closer()
            if hasattr(result, "__await__"):
                await result
        except Exception:
            pass
    _PCS.clear()
    _SESSIONS.clear()


@asynccontextmanager
async def _lifespan(app: FastAPI):
    yield
    await _close_pcs()


def create_app() -> FastAPI:
    app = FastAPI(
        title="Reachy Pipecat mock",
        docs_url=None,
        redoc_url=None,
        lifespan=_lifespan,
    )

    @app.get("/status")
    def status() -> dict[str, Any]:
        return _webrtc_status()

    @app.post("/start")
    async def start(request: Request) -> dict[str, Any]:
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}
        transport = str(body.get("transport") or "webrtc").strip().lower()
        if transport != "webrtc":
            raise HTTPException(status_code=400, detail="configured for webrtc only")
        session_id = str(uuid.uuid4())
        _SESSIONS[session_id] = body.get("body") if isinstance(body.get("body"), dict) else {}
        return {"sessionId": session_id}

    async def _offer_body(payload: dict[str, Any]) -> dict[str, str]:
        sdp = payload.get("sdp")
        if not sdp:
            raise HTTPException(status_code=400, detail="sdp is required")
        return await _sdp_answer(str(sdp), str(payload.get("type") or "offer"))

    @app.post("/api/offer")
    async def offer(request: Request) -> dict[str, str]:
        payload = await request.json()
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="invalid offer")
        return await _offer_body(payload)

    @app.post("/sessions/{session_id}/api/offer")
    async def session_offer(session_id: str, request: Request) -> dict[str, str]:
        if session_id not in _SESSIONS:
            # Still answer: the live runner mints a session on direct /api/offer.
            _SESSIONS[session_id] = {}
        payload = await request.json()
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="invalid offer")
        return await _offer_body(payload)

    @app.patch("/api/offer")
    async def ice_patch(request: Request) -> dict[str, str]:
        payload = await request.json()
        if not isinstance(payload, dict) or not payload.get("pc_id"):
            raise HTTPException(status_code=400, detail="pc_id is required")
        return {"status": "success"}

    @app.patch("/sessions/{session_id}/api/offer")
    async def session_ice_patch(session_id: str, request: Request) -> dict[str, str]:
        return await ice_patch(request)

    @app.exception_handler(HTTPException)
    async def _http_exc(_request: Request, exc: HTTPException) -> JSONResponse:
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)

    return app
