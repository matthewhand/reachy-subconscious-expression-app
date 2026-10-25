"""SmallWebRTC client for the stock Pipecat ``-t webrtc`` runner.

Off unless ``REACHY_PIPECAT_ENABLED`` is set and ``REACHY_PIPECAT_URL``
is allowed by processing_scope. Handshake:

1. GET /status — require ``webrtc``
2. POST /start {transport: webrtc, body: {voice_mode, persona, …}}
3. createDataChannel("chat", ordered=True) — Pipecat SmallWebRTC label
4. createOffer (aiortc); SDP must include ``m=application``
5. setLocalDescription; send once a host ICE candidate is in (trickle
   the rest). Do not wait for a full STUN gather on a LAN.
6. POST /api/offer {sdp, type, request_data}
7. PATCH /api/offer {pc_id, candidates}

Do not install ``pipecat-ai`` on the robot. ``aiortc`` is the optional
``[webrtc]`` extra.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any
from urllib.parse import urljoin

import httpx

from . import pipecat_transport as pt
from . import voice_mode as vm

logger = logging.getLogger(__name__)

# Official @pipecat-ai/small-webrtc-transport JS client:
#   this.dc = this.createDataChannel("chat", { ordered: true })
# The server listens on pc.on("datachannel") and does not filter by
# label; matching the client label/ordering keeps SCTP/RTVI aligned.
DATA_CHANNEL_LABEL = "chat"
DATA_CHANNEL_ORDERED = True
DEFAULT_ICE_GATHER_TIMEOUT_S = 0.8
DATA_CHANNEL_PING_S = 1.0


class DataChannelFailed(RuntimeError):
    """Peer could not create the SmallWebRTC data channel."""


def sdp_has_application_mline(sdp: str) -> bool:
    """True when the SDP negotiates a data-channel (SCTP) m-line."""
    for line in (sdp or "").splitlines():
        if line.startswith("m=application"):
            return True
    return False


def _has_host_ice(candidates: list[dict[str, Any]]) -> bool:
    for item in candidates:
        cand = str(item.get("candidate") or "")
        if " typ host" in f" {cand} ":
            return True
        if cand.rstrip().endswith("typ host"):
            return True
    return False


def attach_data_channel(pc: Any, *, on_open: Any | None = None) -> Any:
    """Create the Pipecat ``chat`` data channel *before* ``createOffer``.

    Raises ``DataChannelFailed`` if the peer cannot create the channel.
    Open/close/message log at debug; errors are logged at ERROR.
    """
    create = getattr(pc, "createDataChannel", None)
    if not callable(create):
        raise DataChannelFailed("peer connection has no createDataChannel")
    try:
        channel = create(DATA_CHANNEL_LABEL, ordered=DATA_CHANNEL_ORDERED)
    except Exception as exc:
        raise DataChannelFailed(str(exc)) from exc
    if channel is None:
        raise DataChannelFailed("createDataChannel returned None")
    _bind_data_channel_events(channel, on_open=on_open)
    return channel


def _bind_data_channel_events(channel: Any, *, on_open: Any | None = None) -> None:
    on = getattr(channel, "on", None)
    if on is None:
        return

    @channel.on("open")
    def _on_open(*_a: Any) -> None:
        logger.debug("pipecat client: data channel open")
        if on_open is not None:
            try:
                on_open()
            except Exception:
                logger.error(
                    "pipecat client: data channel open handler failed",
                    exc_info=True,
                )

    @channel.on("close")
    def _on_close(*_a: Any) -> None:
        logger.debug("pipecat client: data channel closed")

    @channel.on("message")
    def _on_message(message: Any = None, *_a: Any) -> None:
        logger.debug("pipecat client: data channel message")

    @channel.on("error")
    def _on_error(err: Any = None, *_a: Any) -> None:
        logger.error("pipecat client: data channel error: %s", err)


async def apply_local_offer(
    pc: Any,
    offer: Any,
    *,
    ice_candidates: list[dict[str, Any]],
    gather_timeout_s: float | None = None,
) -> None:
    """Apply the local offer without blocking on a full ICE gather.

    aiortc's ``setLocalDescription`` waits for every gatherer (STUN/mDNS
    can stall ~5 s on a multi-homed LAN host). Browsers trickle: they
    send once host candidates exist. If ``localDescription`` is already
    set and a host candidate has arrived, return and let the rest PATCH.
    """
    setter = getattr(pc, "setLocalDescription", None)
    if setter is None:
        raise RuntimeError("peer connection has no setLocalDescription")
    timeout = (
        DEFAULT_ICE_GATHER_TIMEOUT_S
        if gather_timeout_s is None
        else float(gather_timeout_s)
    )
    t0 = time.monotonic()
    task = asyncio.ensure_future(setter(offer))
    try:
        setattr(pc, "_ice_gather_task", task)
    except Exception:
        pass

    def _consume(done: asyncio.Future[Any]) -> None:
        try:
            exc = done.exception()
        except (asyncio.CancelledError, asyncio.InvalidStateError):
            return
        if exc is not None:
            logger.error(
                "pipecat client: setLocalDescription failed after early ICE exit: %s",
                exc,
            )

    task.add_done_callback(_consume)
    deadline = t0 + max(0.0, timeout)
    while not task.done():
        if getattr(pc, "localDescription", None) is not None and _has_host_ice(
            ice_candidates
        ):
            logger.debug(
                "pipecat client: host ICE ready in %.3fs; remaining candidates trickle",
                time.monotonic() - t0,
            )
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=min(0.05, remaining))
        except asyncio.TimeoutError:
            continue
    if task.done():
        await task
        logger.debug(
            "pipecat client: ICE local description ready in %.3fs",
            time.monotonic() - t0,
        )
        return
    logger.debug(
        "pipecat client: ICE gather still running after %.2fs; waiting for local SDP",
        timeout,
    )
    await task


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


def pcm16_16k_to_48k_frames(
    chunk: bytes,
    pending: Any = None,
) -> tuple[Any, Any]:
    """Upsample 16 kHz mono s16le and split into 20 ms / 960-sample frames.

    Chunks longer than 20 ms are kept in full (3× repeat) instead of
    being truncated at 960 samples.
    """
    import numpy as np

    leftover = (
        pending if pending is not None and getattr(pending, "size", 0)
        else np.zeros(0, dtype=np.int16)
    )
    if chunk:
        samples = np.frombuffer(chunk, dtype=np.int16)
        if samples.size:
            leftover = np.concatenate([leftover, np.repeat(samples, 3)])
    frames: list[Any] = []
    while leftover.size >= 960:
        frames.append(leftover[:960].copy())
        leftover = leftover[960:]
    return frames, leftover


def _frame_channel_count(frame: Any, arr_size: int) -> int:
    layout = getattr(frame, "layout", None)
    n = getattr(layout, "nb_channels", None) if layout is not None else None
    if not isinstance(n, int) or n < 1:
        ch = getattr(layout, "channels", None) if layout is not None else None
        if isinstance(ch, int) and ch >= 1:
            n = ch
        else:
            try:
                n = len(ch) if ch is not None else 0
            except TypeError:
                n = 0
    per = getattr(frame, "samples", None)
    if (not isinstance(n, int) or n < 1) and isinstance(per, int) and per > 0:
        if arr_size % per == 0:
            n = arr_size // per
    return n if isinstance(n, int) and n >= 1 else 1


def remote_frame_to_mono_s16(frame: Any) -> Any:
    """Downmix a decoded audio frame to mono int16.

    aiortc's Opus decoder returns packed stereo (layout=stereo, 960
    samples/channel, ``to_ndarray()`` shape ``(1, 1920)`` interleaved).
    Treating that as mono 48 kHz plays a 20 ms frame as 40 ms (half speed,
    an octave low). Packed multi-channel is reshaped ``(-1, C)`` and
    averaged; planar ``(C, N)`` is averaged across channels; mono passes
    through.
    """
    import numpy as np

    arr = np.asarray(frame.to_ndarray())
    if arr.size == 0:
        return np.zeros(0, dtype=np.int16)
    src_float = bool(np.issubdtype(arr.dtype, np.floating))
    channels = _frame_channel_count(frame, int(arr.size))
    planar = bool(getattr(getattr(frame, "format", None), "is_planar", False))
    if arr.ndim == 1:
        work = arr
        if channels >= 2 and work.size % channels == 0:
            work = work.reshape(-1, channels).mean(axis=1)
    elif planar or (channels >= 2 and arr.shape[0] == channels):
        work = arr.mean(axis=0)
    elif channels >= 2 and arr.size % channels == 0:
        work = arr.reshape(-1, channels).mean(axis=1)
    else:
        work = arr.reshape(-1)
    work = np.asarray(work)
    if src_float:
        work = np.clip(work * 32767.0, -32768, 32767)
    else:
        work = np.clip(np.rint(work), -32768, 32767)
    return work.astype(np.int16)


def ice_candidate_dict(candidate: Any) -> dict[str, Any] | None:
    if candidate is None:
        return None
    cand = getattr(candidate, "candidate", None)
    if not cand:
        return None
    return {
        "candidate": cand,
        "sdp_mid": getattr(candidate, "sdpMid", None),
        "sdp_mline_index": getattr(candidate, "sdpMLineIndex", None),
    }


def _new_mic_track(queue: asyncio.Queue[bytes]):
    from aiortc import MediaStreamTrack
    from av import AudioFrame
    import numpy as np

    class QueuedPcmTrack(MediaStreamTrack):
        kind = "audio"

        def __init__(self) -> None:
            super().__init__()
            self._ts = 0
            self._pending = np.zeros(0, dtype=np.int16)

        async def recv(self):
            while self._pending.size < 960:
                try:
                    chunk = await asyncio.wait_for(queue.get(), timeout=0.02)
                except asyncio.TimeoutError:
                    chunk = b""
                if chunk:
                    samples = np.frombuffer(chunk, dtype=np.int16)
                    if samples.size:
                        self._pending = np.concatenate([
                            self._pending, np.repeat(samples, 3),
                        ])
                else:
                    need = 960 - int(self._pending.size)
                    if need > 0:
                        self._pending = np.concatenate([
                            self._pending, np.zeros(need, dtype=np.int16),
                        ])
                    break
            up = self._pending[:960].copy()
            self._pending = self._pending[960:]
            if up.size == 0:
                up = np.zeros(960, dtype=np.int16)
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


READY_TIMEOUT_ENV = "REACHY_PIPECAT_READY_TIMEOUT_S"
DEFAULT_READY_TIMEOUT_S = 5.0


def ready_timeout_s() -> float:
    raw = (os.environ.get(READY_TIMEOUT_ENV) or "").strip()
    if not raw:
        return DEFAULT_READY_TIMEOUT_S
    try:
        val = float(raw)
    except ValueError:
        return DEFAULT_READY_TIMEOUT_S
    if val < 0:
        return 0.0
    return val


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
        self._remote: asyncio.Queue[tuple[int, bytes]] | None = None
        self._stop = asyncio.Event()
        self._dc: Any = None
        self._dc_ping_task: asyncio.Task[None] | None = None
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
        self._remote = asyncio.Queue(maxsize=50)
        self._task = asyncio.get_running_loop().create_task(
            self._run(), name="pipecat-webrtc",
        )

    def push_remote_pcm(self, pcm: bytes, sample_rate: int = 48000) -> None:
        if not pcm:
            return
        q = self._remote
        if q is None:
            self._remote = asyncio.Queue(maxsize=50)
            q = self._remote
        try:
            q.put_nowait((int(sample_rate), bytes(pcm)))
        except asyncio.QueueFull:
            try:
                q.get_nowait()
                q.put_nowait((int(sample_rate), bytes(pcm)))
            except Exception:
                return
        except Exception:
            return

    async def take_remote_pcm(self, timeout: float = 0.1) -> tuple[int, bytes] | None:
        q = self._remote
        if q is None:
            return None
        try:
            return await asyncio.wait_for(q.get(), timeout=timeout)
        except (asyncio.TimeoutError, Exception):
            return None

    def drop_remote_pcm(self) -> None:
        """Discard inbound remote PCM not yet handed to the reply queue."""
        q = self._remote
        if q is None:
            return
        while True:
            try:
                q.get_nowait()
            except Exception:
                return

    def _start_data_channel_ping(self, channel: Any) -> None:
        if self._dc_ping_task is not None and not self._dc_ping_task.done():
            return
        sender = getattr(channel, "send", None)
        if sender is None:
            return

        async def _ping() -> None:
            while not self._closed:
                try:
                    state = getattr(channel, "readyState", "open")
                    if state == "open":
                        sender(f"ping: {int(time.time() * 1000)}")
                except Exception:
                    logger.error(
                        "pipecat client: data channel ping failed",
                        exc_info=True,
                    )
                    return
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=DATA_CHANNEL_PING_S)
                    return
                except asyncio.TimeoutError:
                    continue

        try:
            self._dc_ping_task = asyncio.get_running_loop().create_task(
                _ping(), name="pipecat-dc-ping",
            )
        except Exception:
            logger.error("pipecat client: data channel ping task failed", exc_info=True)

    async def close(self) -> None:
        self._closed = True
        self._ready = False
        self._stop.set()
        ping = self._dc_ping_task
        self._dc_ping_task = None
        if ping is not None and not ping.done():
            ping.cancel()
            try:
                await ping
            except (asyncio.CancelledError, Exception):
                pass
        dc = self._dc
        self._dc = None
        if dc is not None:
            closer = getattr(dc, "close", None)
            if closer is not None:
                try:
                    closer()
                except Exception:
                    pass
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

    async def _consume_remote(self, track: Any) -> None:
        while not self._closed:
            try:
                frame = await asyncio.wait_for(track.recv(), timeout=0.5)
            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("pipecat client: remote track ended", exc_info=True)
                self.request_close()
                break
            try:
                pcm = remote_frame_to_mono_s16(frame)
                sr = int(getattr(frame, "sample_rate", 48000) or 48000)
                self.push_remote_pcm(pcm.tobytes(), sr)
            except Exception:
                logger.debug("pipecat client: remote frame skipped", exc_info=True)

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
            ice_candidates: list[dict[str, Any]] = []
            on = getattr(pc, "on", None)
            if on is not None:
                @pc.on("icecandidate")
                def _on_ice(candidate):
                    payload = ice_candidate_dict(candidate)
                    if payload:
                        ice_candidates.append(payload)

                @pc.on("track")
                def _on_track(track):
                    if getattr(track, "kind", None) != "audio":
                        return
                    try:
                        asyncio.get_running_loop().create_task(
                            self._consume_remote(track),
                            name="pipecat-remote-audio",
                        )
                    except Exception:
                        logger.debug("pipecat client: remote track skip", exc_info=True)

            if self._audio is not None:
                try:
                    track = _new_mic_track(self._audio)
                    add_tr = getattr(pc, "addTransceiver", None)
                    if add_tr is not None:
                        add_tr(track, direction="sendrecv")
                    else:
                        adder = getattr(pc, "addTrack", None)
                        if adder is not None:
                            adder(track)
                except Exception:
                    logger.debug("pipecat client: mic track skipped", exc_info=True)

            try:
                self._dc = attach_data_channel(
                    pc,
                    on_open=lambda: self._start_data_channel_ping(self._dc),
                )
            except DataChannelFailed as exc:
                logger.error("pipecat client: data channel failed: %s", exc)
                self._dc = None

            offer = await pc.createOffer()
            await apply_local_offer(pc, offer, ice_candidates=ice_candidates)
            offer_sdp = getattr(pc.localDescription, "sdp", None) or getattr(offer, "sdp")
            if not sdp_has_application_mline(str(offer_sdp or "")):
                logger.error(
                    "pipecat client: offer SDP has no m=application "
                    "(data channel missing from negotiate)"
                )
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
                    json={"pc_id": self.pc_id, "candidates": ice_candidates},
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


async def wait_until_ready(timeout: float | None = None) -> bool:
    """Poll the live client until ``ready`` or the timeout elapses.

    ``ensure_running`` only starts the handshake task. A conversation
    must wait here so a client that connects a moment later is used
    instead of a sticky fallback.
    """
    limit = ready_timeout_s() if timeout is None else float(timeout)
    client = get_client()
    if getattr(client, "ready", False):
        return True
    if limit <= 0:
        return bool(getattr(client, "ready", False))
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        if getattr(client, "ready", False):
            return True
        await asyncio.sleep(0.05)
    return bool(getattr(client, "ready", False))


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
