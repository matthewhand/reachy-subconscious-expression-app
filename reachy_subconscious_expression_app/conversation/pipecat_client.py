"""SmallWebRTC client for the stock Pipecat ``-t webrtc`` runner.

Off unless ``REACHY_PIPECAT_ENABLED`` is set and ``REACHY_PIPECAT_URL``
is allowed by processing_scope. Handshake:

1. GET /status — require ``webrtc``
2. POST /start {transport: webrtc, body: {voice_mode, persona, …}}
3. createOffer (aiortc)
4. POST /api/offer {sdp, type, request_data}
5. PATCH /api/offer {pc_id, candidates}

Do not install ``pipecat-ai`` on the robot. ``aiortc`` is the optional
``[webrtc]`` extra.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from urllib.parse import urljoin

import httpx

from . import pipecat_transport as pt
from . import voice_mode as vm

logger = logging.getLogger(__name__)


def aiortc_available() -> bool:
    try:
        import aiortc  # noqa: F401
        return True
    except Exception:
        return False


def _new_peer_connection(ice=None):
    from aiortc import RTCConfiguration, RTCIceServer, RTCPeerConnection

    if ice:
        servers = [RTCIceServer(urls=u) for u in ice]
        return RTCPeerConnection(RTCConfiguration(iceServers=servers))
    return RTCPeerConnection()


def _new_mic_track(queue: asyncio.Queue[bytes]):
    from aiortc import MediaStreamTrack
    from av import AudioFrame
    import numpy as np

    class QueuedPcmTrack(MediaStreamTrack):
        kind = "audio"

        def __init__(self) -> None:
            super().__init__()
            self._ts = 0

        async def recv(self):
            try:
                chunk = await asyncio.wait_for(queue.get(), timeout=0.02)
            except asyncio.TimeoutError:
                chunk = b"\x00\x00" * 320
            # 16 kHz mono s16le → 48 kHz for Opus.
            samples = np.frombuffer(chunk, dtype=np.int16)
            if samples.size == 0:
                samples = np.zeros(320, dtype=np.int16)
            if samples.size < 960:
                up = np.repeat(samples, max(1, 960 // max(len(samples), 1)))[:960]
            else:
                up = samples[:960]
            frame = AudioFrame.from_ndarray(up.reshape(1, -1), format="s16", layout="mono")
            frame.sample_rate = 48000
            frame.pts = self._ts
            self._ts += up.size
            return frame

    return QueuedPcmTrack()


def session_options(*, voice_mode: str, persona: str = "") -> dict[str, str]:
    body = {"voice_mode": voice_mode}
    if persona:
        body["persona"] = persona
    return body


def enabled() -> bool:
    return vm.pipecat_enabled()


class PipecatClient:
    def __init__(self, *, base_url: str | None = None) -> None:
        self._url_override = (base_url or "").rstrip("/") or None
        self._state = "closed"
        self._ready = False
        self._closed = True
        self._task: asyncio.Task[None] | None = None
        self._pc: Any = None
        self._audio: asyncio.Queue[bytes] | None = None
        self._stop = asyncio.Event()
        self.session_id: str | None = None
        self.pc_id: str | None = None

    @property
    def state(self) -> str:
        return self._state

    @property
    def ready(self) -> bool:
        return self._ready and not self._closed

    def base_url(self) -> str | None:
        if self._url_override:
            return self._url_override
        return vm.pipecat_url()

    def _set_state(self, state: str) -> None:
        if state == self._state:
            return
        self._state = state
        logger.info("pipecat client: %s", state)

    def feed(self, chunk: bytes) -> None:
        if not self._ready or self._closed or not chunk:
            return
        q = self._audio
        if q is None:
            return
        try:
            q.put_nowait(bytes(chunk))
        except asyncio.QueueFull:
            try:
                q.get_nowait()
                q.put_nowait(bytes(chunk))
            except Exception:
                return
        except Exception:
            return

    async def ensure_running(self) -> None:
        url = self.base_url()
        if not url or not (enabled() or self._url_override):
            self._set_state("disabled")
            return
        if not aiortc_available():
            # A leftover _pc from a failed session is not a substitute.
            leftover = self._pc
            self._pc = None
            if leftover is not None:
                closer = getattr(leftover, "close", None)
                if closer is not None:
                    try:
                        result = closer()
                        if asyncio.iscoroutine(result):
                            await result
                    except Exception:
                        pass
            self._set_state("disabled")
            logger.error("pipecat client: aiortc is not installed")
            return
        self._closed = False
        self._stop = asyncio.Event()
        if self._task is not None and not self._task.done():
            return
        self._audio = asyncio.Queue(maxsize=50)
        self._task = asyncio.get_running_loop().create_task(
            self._run(), name="pipecat-webrtc",
        )

    async def close(self) -> None:
        self._closed = True
        self._ready = False
        self._stop.set()
        pc = self._pc
        self._pc = None
        if pc is not None:
            closer = getattr(pc, "close", None)
            if closer is not None:
                try:
                    result = closer()
                    if asyncio.iscoroutine(result):
                        await result
                except Exception:
                    pass
        task = self._task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._task = None
        self._set_state("closed")

    def request_close(self) -> None:
        self._closed = True
        self._ready = False
        try:
            self._stop.set()
        except Exception:
            pass
        self._set_state("closed")

    async def _run(self) -> None:
        try:
            await self._session()
        except asyncio.CancelledError:
            self._set_state("closed")
            raise
        except Exception:
            logger.exception("pipecat client: session failed")
            self._ready = False
            self._set_state("disconnected")

    async def _session(self) -> None:
        base = self.base_url()
        if not base:
            self._set_state("disabled")
            return
        pt.make_transport(vm.pipecat_transport_name(), base_url=base)
        self._set_state("connecting")
        timeout = httpx.Timeout(connect=2.0, read=8.0, write=4.0, pool=2.0)
        async with httpx.AsyncClient(timeout=timeout) as http:
            status = await http.get(urljoin(base + "/", "status"))
            body = status.json()
            transports = body.get("transports") or []
            if "webrtc" not in transports:
                raise RuntimeError("runner does not list webrtc")
            persona = ""
            try:
                from ..identity.personas import current_persona
                persona = current_persona().id
            except Exception:
                persona = ""
            options = session_options(voice_mode=vm.MODE_PIPECAT, persona=persona)
            started = await http.post(
                urljoin(base + "/", "start"),
                json={"transport": "webrtc", "body": options},
            )
            if started.status_code != 200:
                raise RuntimeError(f"POST /start HTTP {started.status_code}")
            start_body = started.json()
            self.session_id = start_body.get("sessionId")

            pc = _new_peer_connection()
            self._pc = pc
            add_tr = getattr(pc, "addTransceiver", None)
            if add_tr is not None:
                add_tr("audio", direction="sendrecv")
            if self._audio is not None:
                try:
                    track = _new_mic_track(self._audio)
                    adder = getattr(pc, "addTrack", None)
                    if adder is not None:
                        adder(track)
                except Exception:
                    logger.debug("pipecat client: mic track skipped", exc_info=True)

            offer = await pc.createOffer()
            await pc.setLocalDescription(offer)
            offer_sdp = getattr(pc.localDescription, "sdp", None) or getattr(offer, "sdp")
            offer_path = (
                f"sessions/{self.session_id}/api/offer"
                if self.session_id else "api/offer"
            )
            answer = await http.post(
                urljoin(base + "/", offer_path),
                json={
                    "sdp": offer_sdp,
                    "type": "offer",
                    "request_data": options,
                },
            )
            if answer.status_code != 200:
                raise RuntimeError(f"POST /api/offer HTTP {answer.status_code}")
            ans = answer.json()
            self.pc_id = ans.get("pc_id")
            remote = ans.get("sdp")
            if not remote:
                raise RuntimeError("POST /api/offer returned no remote SDP")
            applied_remote = False
            try:
                from aiortc import RTCSessionDescription
                await pc.setRemoteDescription(
                    RTCSessionDescription(sdp=remote, type=ans.get("type") or "answer"),
                )
                applied_remote = True
            except Exception:
                setter = getattr(pc, "setRemoteDescription", None)
                if setter is not None:
                    try:
                        await setter(type("D", (), {
                            "sdp": remote,
                            "type": ans.get("type") or "answer",
                        })())
                        applied_remote = True
                    except Exception:
                        applied_remote = False
            if not applied_remote:
                raise RuntimeError("failed to apply remote SDP")
            if self.pc_id:
                await http.patch(
                    urljoin(base + "/", "api/offer"),
                    json={"pc_id": self.pc_id, "candidates": []},
                )
        self._ready = True
        self._set_state("connected")
        try:
            await self._stop.wait()
        except asyncio.CancelledError:
            raise


_CLIENT: PipecatClient | None = None


def get_client() -> PipecatClient:
    global _CLIENT
    if _CLIENT is None:
        _CLIENT = PipecatClient()
    return _CLIENT


def reset_for_tests() -> None:
    global _CLIENT
    client = _CLIENT
    _CLIENT = None
    if client is None:
        return
    client.request_close()


def feed(chunk: bytes) -> None:
    try:
        if not enabled():
            return
        get_client().feed(chunk)
    except Exception:
        logger.debug("pipecat client: feed failed", exc_info=True)


async def start_for_conversation() -> None:
    try:
        if not enabled():
            return
        await get_client().ensure_running()
    except Exception:
        logger.debug("pipecat client: start failed", exc_info=True)


async def stop_for_conversation() -> None:
    try:
        await get_client().close()
    except Exception:
        logger.debug("pipecat client: stop failed", exc_info=True)
