"""SmallWebRTC client for the stock Pipecat ``-t webrtc`` runner.

Off unless ``REACHY_PIPECAT_ENABLED`` is set and ``REACHY_PIPECAT_URL``
is allowed by processing_scope. Handshake:

1. GET /status — require ``webrtc``
2. POST /start {transport: webrtc, body: {voice_mode, persona, …}}
3. Host-only ICE unless the runner returned ``iceConfig`` *and* cloud
   ICE is allowed (``cloud`` scope or ``REACHY_PIPECAT_ALLOW_CLOUD``).
   ``iceServers=None`` is Google STUN in aiortc — never do that on LAN.
4. createDataChannel("chat", ordered=True) — Pipecat SmallWebRTC label
5. createOffer (aiortc); SDP must include ``m=application``
6. setLocalDescription; send once a host ICE candidate is in. Do not
   wait for a full STUN gather on a LAN. Cancel leftover gather once
   connected so aioice STUN retries cannot ``InvalidStateError``.
7. POST /api/offer {sdp, type, request_data}
8. PATCH /api/offer {pc_id, candidates} — real candidates only, and
   only before ICE is connected. Never the empty end-of-candidates
   marker (Pipecat 1.14.0 500s). Stop trickling once connected.

After an unexpected drop: bounded reconnect
(``REACHY_PIPECAT_RECONNECT``, default 2) with backoff, logged ERROR.
If reconnect fails, leave chat via ``VERB_SLEEP`` (wake-word re-arms).
Never silently fall back to another voice path.

Do not install ``pipecat-ai`` on the robot. ``aiortc`` is the optional
``[webrtc]`` extra.
"""

from __future__ import annotations

import asyncio
import collections
import json
import logging
import os
import time
from typing import Any
from urllib.parse import urljoin

import httpx

from . import pipecat_transport as pt
from . import pipeline_catalog
from . import voice_mode as vm
from . import wake_preroll
from . import pipecat_mic_thread as _mic_thread
from . import opus_proc as _opus_proc
from . import pipecat_tools as _ptools
from .wake_preroll import WAKE_PREROLL_MAX_S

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
        if is_end_of_candidates(item):
            continue
        cand = str(item.get("candidate") or "")
        if " typ host" in f" {cand} ":
            return True
        if cand.rstrip().endswith("typ host"):
            return True
    return False


def _strip_candidate_prefix(raw: str) -> str:
    line = (raw or "").strip()
    if line.lower().startswith("candidate:"):
        return line.split(":", 1)[1].strip()
    return line


def is_end_of_candidates(payload: dict[str, Any] | None) -> bool:
    if not payload:
        return False
    return str(payload.get("candidate") or "") == ""


def ice_servers_from_start(start_body: dict[str, Any] | None) -> list[str]:
    """STUN/TURN URLs from ``POST /start``. Host-only unless cloud ICE is allowed.

    aiortc treats ``iceServers=None`` as Google STUN. LAN stays fail-closed:
    ignore runner ``iceConfig`` unless the scope is cloud or
    ``REACHY_PIPECAT_ALLOW_CLOUD`` is set.
    """
    if not ice_config_allowed():
        return []
    body = start_body if isinstance(start_body, dict) else {}
    cfg = body.get("iceConfig") or body.get("ice_config") or {}
    if not isinstance(cfg, dict):
        return []
    servers = cfg.get("iceServers") or cfg.get("ice_servers") or []
    urls: list[str] = []
    if isinstance(servers, dict):
        servers = [servers]
    for item in servers:
        if isinstance(item, str) and item.strip():
            urls.append(item.strip())
            continue
        if not isinstance(item, dict):
            continue
        raw = item.get("urls") or item.get("url")
        if isinstance(raw, list):
            urls.extend(str(u).strip() for u in raw if str(u).strip())
        elif raw:
            urls.append(str(raw).strip())
    return urls


def ice_config_allowed() -> bool:
    try:
        from ..core.processing_scope import current as scope_now
        from ..core.processing_scope import pipecat_allow_cloud
        if scope_now() == "cloud" or pipecat_allow_cloud():
            return True
    except Exception:
        return False
    return False


def peer_connection_usable(pc: Any) -> bool | None:
    """True/False when the peer exposes ICE state; None if it does not."""
    cs = getattr(pc, "connectionState", None)
    if cs == "connected":
        return True
    if cs in ("failed", "closed", "disconnected"):
        return False
    ice = getattr(pc, "iceConnectionState", None)
    if ice in ("connected", "completed"):
        return True
    if ice in ("failed", "closed", "disconnected"):
        return False
    if cs is None and ice is None:
        return None
    return False


async def wait_local_description_applied(pc: Any) -> None:
    """Finish ``setLocalDescription`` before applying the remote answer."""
    task = getattr(pc, "_ice_gather_task", None)
    if task is None:
        return
    await task


async def wait_peer_connected(pc: Any, stop: asyncio.Event, timeout: float) -> bool:
    """Wait until the peer is usable, or succeed if it has no ICE state.

    Polls only — do not register ``pc.on`` handlers here. aiortc keeps
    one handler per event; extra binds would replace ICE/DC INFO logs.
    """
    usable = peer_connection_usable(pc)
    if usable is True or usable is None:
        return True
    if usable is False and getattr(pc, "connectionState", None) in (
        "failed", "closed", "disconnected",
    ):
        return False
    deadline = time.monotonic() + max(0.0, timeout)
    while time.monotonic() < deadline:
        flag = peer_connection_usable(pc)
        if flag is True or flag is None:
            return True
        if flag is False and getattr(pc, "connectionState", None) in (
            "failed", "closed", "disconnected",
        ):
            return False
        if stop.is_set():
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            await asyncio.wait_for(stop.wait(), timeout=min(0.05, remaining))
            return False
        except asyncio.TimeoutError:
            continue
    return peer_connection_usable(pc) is not False


def attach_data_channel(
    pc: Any, *, on_open: Any | None = None, on_message: Any | None = None,
) -> Any:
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
    _bind_data_channel_events(channel, on_open=on_open, on_message=on_message)
    return channel


_RTVI_REPLY_TYPES = ("bot-llm-text", "bot-tts-text", "bot-transcription")


def note_rtvi_text(message: Any) -> None:
    """Issue #205: copy RTVI heard/reply text into the in-memory Health ring.

    A cheap substring test runs first so audio-level and metrics messages
    never pay for a JSON parse.
    """
    if not isinstance(message, (str, bytes)):
        return
    raw = message.decode("utf-8", "ignore") if isinstance(message, bytes) else message
    if "bot-started-speaking" in raw:
        # Issue #221: a server reply boundary splits the reply meter.
        try:
            from . import reply_audio_meter
            reply_audio_meter.METER.server_boundary()
        except Exception:
            logger.debug("pipecat client: reply boundary not metered", exc_info=True)
        return
    if "transcription" not in raw and "-text" not in raw:
        return
    try:
        msg = json.loads(raw)
    except Exception:
        return
    if not isinstance(msg, dict):
        return
    kind = msg.get("type")
    data = msg.get("data") if isinstance(msg.get("data"), dict) else {}
    text = data.get("text")
    if not isinstance(text, str) or not text:
        return
    try:
        from ..core import obs_status
        if kind == "user-transcription" and data.get("final", True):
            obs_status.note_heard_text(text)
        elif kind in _RTVI_REPLY_TYPES:
            obs_status.note_reply_text(text, kind)
    except Exception:
        pass


def _bind_data_channel_events(
    channel: Any, *, on_open: Any | None = None, on_message: Any | None = None,
) -> None:
    on = getattr(channel, "on", None)
    if on is None:
        return

    @channel.on("open")
    def _on_open(*_a: Any) -> None:
        logger.info("pipecat client: data channel open")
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
        logger.info("pipecat client: data channel closed")

    @channel.on("message")
    def _on_message(message: Any = None, *_a: Any) -> None:
        logger.debug("pipecat client: data channel message")
        note_rtvi_text(message)
        if on_message is not None:
            try:
                on_message(message)
            except Exception:
                logger.error("pipecat client: data channel message handler failed",
                             exc_info=True)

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


def should_trickle_ice(
    payload: dict[str, Any] | None, *, ice_connected: bool,
) -> bool:
    """Send a candidate PATCH only before ICE is up, never the empty marker.

    A late PATCH after ``connected`` can hit aioice ``InvalidStateError`` on
    STUN retry (field: +12 s after a 0.7 s connect). Pipecat 1.14.0 500s on
    an empty end-of-candidates string. The JS client also skips that marker.
    """
    if not payload or is_end_of_candidates(payload):
        return False
    if ice_connected:
        return False
    return bool(str(payload.get("candidate") or "").strip())


def _new_peer_connection(ice=None):
    from aiortc import RTCConfiguration, RTCIceServer, RTCPeerConnection

    # iceServers=None means Google STUN in aiortc. Empty list is host-only.
    urls = list(ice or [])
    servers = [RTCIceServer(urls=u) for u in urls]
    return RTCPeerConnection(RTCConfiguration(iceServers=servers))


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


FAST_DOWNMIX_ENV = "REACHY_PIPECAT_FAST_DOWNMIX"


def _fast_downmix_enabled() -> bool:
    return (os.environ.get(FAST_DOWNMIX_ENV) or "").strip().lower() in (
        "1", "true", "yes", "on")


def _fast_downmix_s16(arr: Any, channels: int, planar: bool) -> Any:
    """Packed int16 stereo to mono with integer math, or None if not that.

    Issue #221: the float path (mean, rint, clip) was ~25% of the conv
    loop's busy samples at 50 frames/s. Floor of the pair average differs
    from the float path by at most 1 LSB and cannot overflow.
    """
    import numpy as np

    if planar or channels != 2 or arr.dtype != np.int16 or arr.size % 2:
        return None
    if arr.ndim == 2 and arr.shape[0] == 2:
        return None
    pairs = arr.reshape(-1, 2).astype(np.int32)
    return ((pairs[:, 0] + pairs[:, 1]) >> 1).astype(np.int16)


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
    if _fast_downmix_enabled():
        fast = _fast_downmix_s16(arr, channels, planar)
        if fast is not None:
            return fast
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


def ice_candidate_sdp(candidate: Any) -> str:
    """SDP candidate line for Pipecat ``candidate_from_sdp`` (no prefix)."""
    raw = getattr(candidate, "candidate", None)
    if raw:
        return _strip_candidate_prefix(str(raw))
    foundation = getattr(candidate, "foundation", None)
    ip = getattr(candidate, "ip", None)
    if foundation is None or ip is None:
        return ""
    component = getattr(candidate, "component", 1)
    protocol = getattr(candidate, "protocol", None) or "udp"
    priority = getattr(candidate, "priority", 0)
    port = getattr(candidate, "port", 0)
    kind = getattr(candidate, "type", None) or "host"
    return f"{foundation} {component} {protocol} {priority} {ip} {port} typ {kind}"


def ice_candidate_dict(candidate: Any) -> dict[str, Any] | None:
    """SmallWebRTC PATCH item: ``{candidate, sdp_mid, sdp_mline_index}``.

    ``None`` is the RFC 8840 end-of-candidates marker (empty ``candidate``).
    ``sdp_mid`` / ``sdp_mline_index`` are always str/int — the runner's
    ``IceCandidate`` dataclass 422s on null.
    """
    if candidate is None:
        return {"candidate": "", "sdp_mid": "0", "sdp_mline_index": 0}
    line = ice_candidate_sdp(candidate)
    if not line and not is_end_of_candidates({"candidate": line}):
        return None
    mid = getattr(candidate, "sdpMid", None)
    if mid is None:
        mid = getattr(candidate, "sdp_mid", None)
    index = getattr(candidate, "sdpMLineIndex", None)
    if index is None:
        index = getattr(candidate, "sdp_mline_index", None)
    try:
        index_i = int(index) if index is not None else 0
    except (TypeError, ValueError):
        index_i = 0
    return {
        "candidate": line,
        "sdp_mid": str(mid) if mid is not None and str(mid) else "0",
        "sdp_mline_index": index_i,
    }


MIC_RATE = 48000
MIC_FRAME = 960  # 20 ms @ 48 kHz
MIC_MAX_PENDING = MIC_RATE // 5  # 200 ms backlog before the lag cap runs
MIC_HARD_MAX_PENDING = MIC_RATE  # 1 s; past this even speech is dropped
MIC_RESYNC_S = 0.2
# Audio kept ahead of speech: sent as pre-roll when the session goes live,
# and never skipped by the lag cap in front of a speech onset. Bark3 loses
# the first word when ~100 ms of the onset is missing.
MIC_PREROLL_S = 0.3
MIC_QUIET_RMS = 0.03 * 32768  # room hum sits near 0.012-0.02
MIC_TRIM_LOG_INTERVAL_S = 5.0


def trim_mic_backlog(pending):
    """Bound mic latency after a stall without clipping a speech onset.

    Skips quiet 20 ms frames from the front, but keeps ``MIC_PREROLL_S``
    ahead of the first non-quiet frame. Speech itself is only dropped
    (oldest first) past ``MIC_HARD_MAX_PENDING``. Returns
    ``(kept, quiet_samples_dropped, loud_samples_dropped)``.
    """
    import numpy as np

    if pending.size <= MIC_MAX_PENDING:
        return pending, 0, 0
    n = pending.size // MIC_FRAME
    frames = pending[: n * MIC_FRAME].reshape(n, MIC_FRAME).astype(np.float32)
    rms = np.sqrt(np.mean(frames * frames, axis=1))
    quiet = rms < max(MIC_QUIET_RMS, float(rms.max()) / 4.0)
    loud_idx = np.flatnonzero(~quiet)
    first_loud = int(loud_idx[0]) if loud_idx.size else n
    guard = int(MIC_PREROLL_S * MIC_RATE) // MIC_FRAME
    skip = max(0, first_loud - guard)
    kept = pending[skip * MIC_FRAME:]
    quiet_dropped = skip * MIC_FRAME
    loud_dropped = 0
    if kept.size > MIC_HARD_MAX_PENDING:
        loud_dropped = kept.size - MIC_HARD_MAX_PENDING
        kept = kept[-MIC_HARD_MAX_PENDING:]
    return kept, quiet_dropped, loud_dropped


def trim_backlog_keep_speech(pending, max_samples):
    """Drop only quiet backlog; speech is kept up to ``max_samples``.

    A 20 ms frame is speech when its RMS >= ``MIC_QUIET_RMS`` (energy only,
    no VAD). Frames within ``MIC_PREROLL_S`` of speech are kept too, so
    onsets and word tails survive. The oldest other quiet frames go until
    the backlog fits ``MIC_MAX_PENDING`` (the quiet ceiling). Only if what
    is left still exceeds ``max_samples`` is the oldest audio dropped and
    reported as loud. Returns ``(kept, quiet_dropped, loud_dropped)``.
    """
    import numpy as np

    if pending.size <= MIC_MAX_PENDING:
        return pending, 0, 0
    n = pending.size // MIC_FRAME
    frames = pending[: n * MIC_FRAME].reshape(n, MIC_FRAME).astype(np.float32)
    loud = np.sqrt(np.mean(frames * frames, axis=1)) >= MIC_QUIET_RMS
    guard = int(MIC_PREROLL_S * MIC_RATE) // MIC_FRAME
    protected = loud.copy()
    for k in range(1, guard + 1):
        protected[k:] |= loud[:-k]
        protected[:-k] |= loud[k:]
    need = -(-(pending.size - MIC_MAX_PENDING) // MIC_FRAME)
    drop_idx = np.flatnonzero(~protected)[:need]
    keep = np.ones(n, dtype=bool)
    keep[drop_idx] = False
    kept = np.concatenate([frames.astype(np.int16)[keep].reshape(-1), pending[n * MIC_FRAME:]])
    quiet_dropped = int(drop_idx.size) * MIC_FRAME
    loud_dropped = 0
    if kept.size > max_samples:
        loud_dropped = kept.size - max_samples
        kept = kept[-max_samples:]
    return kept, quiet_dropped, loud_dropped


# Wake pre-roll (#200): the words said between the wake word and the track
# going live are sent first, MIC_CATCHUP_SPEED x real time, with the lag
# cap off until the backlog is drained.
MIC_CATCHUP_SPEED = 3.0
MIC_CATCHUP_MAX_PENDING = int((WAKE_PREROLL_MAX_S + 2.0) * MIC_RATE)


# Chunks (20 ms each from the conv mic) queued for the track. aiortc only
# starts reading after DTLS is up (~1 s after connect) and the conv mic
# pump can flush its own backlog in one go, so hold several seconds (#203).
MIC_FEED_QUEUE_MAX = 250
MIC_FEED_DROP_LOG_EVERY = 50


def new_mic_queue() -> "asyncio.Queue[bytes]":
    return asyncio.Queue(maxsize=MIC_FEED_QUEUE_MAX)


class MicPreroll(bytes):
    """Wake-buffer audio queued ahead of the live mic (PCM16 16 kHz mono)."""


def trim_wake_preroll(pcm: bytes) -> tuple[bytes, int]:
    """Drop the quiet lead before the first speech, keeping MIC_PREROLL_S.

    Only the front is trimmed: once speech starts, everything after it is
    kept (pauses included). Returns ``(kept, skipped_ms)``.
    """
    import numpy as np

    samples = np.frombuffer(pcm, dtype=np.int16)
    step = 320  # 20 ms at 16 kHz
    n = samples.size // step
    guard = int(MIC_PREROLL_S * 16000)
    if n == 0:
        return pcm, 0
    frames = samples[: n * step].reshape(n, step).astype(np.float32)
    rms = np.sqrt((frames * frames).mean(axis=1))
    loud = np.nonzero(rms >= max(MIC_QUIET_RMS, float(rms.max()) / 4.0))[0]
    start = int(loud[0]) * step if loud.size else samples.size
    start = max(0, start - guard)
    return samples[start:].tobytes(), start * 1000 // 16000


class _PcmFifo:
    """int16 sample FIFO kept as a deque of chunks.

    ``push`` and ``pop`` cost O(chunk), never O(backlog): the previous
    single-ndarray buffer re-copied the whole backlog for every 20 ms mic
    chunk, so a slow event loop grew the backlog, which slowed the loop
    further (run3p py-spy: 23% of the conv loop) until the lag cap dropped
    speech and ICE consent went unanswered.
    """

    def __init__(self) -> None:
        self._chunks: collections.deque = collections.deque()
        self._head = 0  # samples already consumed from _chunks[0]
        self.size = 0

    def push(self, samples) -> None:
        if samples.size:
            self._chunks.append(samples)
            self.size += int(samples.size)

    def drop_front(self, n: int) -> None:
        n = min(int(n), self.size)
        self.size -= n
        while n:
            first = self._chunks[0]
            left = first.size - self._head
            if n < left:
                self._head += n
                return
            n -= left
            self._chunks.popleft()
            self._head = 0

    def pop(self, n: int):
        """Remove and return the oldest ``n`` samples (requires size >= n)."""
        import numpy as np

        if n > self.size:
            raise ValueError(f"pop {n} from a {self.size}-sample fifo")
        out = np.empty(n, dtype=np.int16)
        filled = 0
        while filled < n:
            first = self._chunks[0]
            take = min(n - filled, first.size - self._head)
            out[filled:filled + take] = first[self._head:self._head + take]
            filled += take
            self._head += take
            if self._head == first.size:
                self._chunks.popleft()
                self._head = 0
        self.size -= n
        return out

    def take_all(self):
        """Remove and return everything as one array (bounded callers only)."""
        import numpy as np

        if not self.size:
            arr = np.zeros(0, dtype=np.int16)
        else:
            parts = list(self._chunks)
            parts[0] = parts[0][self._head:]
            arr = np.concatenate(parts) if len(parts) > 1 else parts[0]
        self._chunks.clear()
        self._head = 0
        self.size = 0
        return arr


MIC_PACING_LOG_S = 5.0


class MicPacingStats:
    """Accounting for the paced mic track, logged every MIC_PACING_LOG_S (#203).

    Live chats skip seconds of "quiet backlog" every 5 s: either more audio
    arrives than real time or the track sends less. This separates the
    two: audio in vs. audio sent, clock resyncs (time the track gave up
    on), how late recv() ran, how far asyncio.sleep overshot (event loop
    lag) and the gap between returning a frame and the next recv() call
    (aiortc sends; since #204 the track encodes Opus itself, timed apart).
    """

    def __init__(self, now: float) -> None:
        self._reset(now)

    def _reset(self, now: float) -> None:
        self.started = now
        self.fed = 0
        self.sent = 0
        self.silent = 0
        self.resyncs = 0
        self.lost_s = 0.0
        self.max_late_s = 0.0
        self.max_oversleep_s = 0.0
        self.gap_sum_s = 0.0
        self.gap_n = 0
        self.max_gap_s = 0.0
        self.encode_sum_s = 0.0
        self.encode_n = 0
        self.max_encode_s = 0.0

    def note_fed(self, samples_48k: int) -> None:
        self.fed += int(samples_48k)

    def note_sent(self, samples_48k: int, *, silent: bool) -> None:
        self.sent += int(samples_48k)
        if silent:
            self.silent += int(samples_48k)

    def note_late(self, late_s: float, *, resynced: bool) -> None:
        self.max_late_s = max(self.max_late_s, late_s)
        if resynced:
            self.resyncs += 1
            self.lost_s += late_s

    def note_sleep(self, asked_s: float, actual_s: float) -> None:
        self.max_oversleep_s = max(self.max_oversleep_s, actual_s - asked_s)

    def note_gap(self, gap_s: float) -> None:
        self.gap_sum_s += gap_s
        self.gap_n += 1
        self.max_gap_s = max(self.max_gap_s, gap_s)

    def note_encode(self, encode_s: float) -> None:
        self.encode_sum_s += encode_s
        self.encode_n += 1
        self.max_encode_s = max(self.max_encode_s, encode_s)

    def maybe_report(self, now: float) -> str | None:
        wall = now - self.started
        if wall < MIC_PACING_LOG_S:
            return None
        mean_gap = self.gap_sum_s / self.gap_n if self.gap_n else 0.0
        mean_enc = self.encode_sum_s / self.encode_n if self.encode_n else 0.0
        msg = (
            "pipecat mic pacing: wall %.2f s, in %.2f s, sent %.2f s "
            "(silence %.2f s), resyncs %d lost %.2f s, max late %d ms, "
            "loop oversleep max %d ms, send gap mean %.1f ms max %d ms, "
            "encode mean %.1f ms max %d ms"
            % (
                wall, self.fed / MIC_RATE, self.sent / MIC_RATE,
                self.silent / MIC_RATE, self.resyncs, self.lost_s,
                self.max_late_s * 1000, self.max_oversleep_s * 1000,
                mean_gap * 1000, self.max_gap_s * 1000,
                mean_enc * 1000, self.max_encode_s * 1000,
            )
        )
        self._reset(now)
        return msg


def prefer_opus(transceiver) -> None:
    """Pin the mic transceiver to Opus (#204): the track hands aiortc
    pre-encoded Opus packets, so any other negotiated codec would be
    garbage. Fails closed if the transceiver cannot be pinned."""
    from aiortc import RTCRtpSender

    setter = getattr(transceiver, "setCodecPreferences", None)
    if setter is None:
        raise RuntimeError("pipecat mic transceiver cannot pin Opus")
    caps = RTCRtpSender.getCapabilities("audio")
    opus = [c for c in caps.codecs if c.mimeType.lower() == "audio/opus"]
    if not opus:
        raise RuntimeError("aiortc has no Opus codec")
    setter(opus)


def _new_mic_track(queue: asyncio.Queue[bytes]):
    """Mic track paced to real time (one 20 ms frame per 20 ms).

    aiortc's sender calls ``recv()`` back to back and does no pacing, so
    the track must. Never await the mic queue itself (a slow producer must
    not stall the encoder tick); sleep only until the next frame is due.
    On underflow send a whole silent frame and keep the partial chunk, so
    speech is never interleaved with zero padding.

    ``recv()`` returns Opus packets encoded inline (#204): aiortc would
    otherwise encode each 20 ms frame in the default executor, and the two
    GIL handoffs per frame in the busy app process cost most of the frame
    budget. The transceiver must be pinned with ``prefer_opus``.
    """
    import collections as _collections
    import fractions

    from aiortc import MediaStreamTrack
    from aiortc.codecs.opus import OpusEncoder
    from av import AudioFrame, Packet
    import numpy as np

    time_base = fractions.Fraction(1, MIC_RATE)
    from . import mic_send_tuning as _mst
    tuning = _mst.settings()  # strict: a bad flag raises at track creation
    speech_max = int(tuning.speech_max_s * MIC_RATE)
    if (not tuning.is_default_encoder() or tuning.catchup_max_s is not None
            or tuning.keep_speech):
        logger.info("pipecat mic: send tuning %s", tuning)

    class PacedPcmTrack(MediaStreamTrack):
        kind = "audio"

        def __init__(self) -> None:
            super().__init__()
            self._ts = 0
            self._t0: float | None = None
            self._pending = _PcmFifo()
            self._quiet_skipped = 0
            self._trim_logged_at = 0.0
            self._catchup = False
            self._catchup_sent = 0
            self._stats: MicPacingStats | None = None
            self._returned_at: float | None = None
            self._encoder = None
            self._ready_packets = _collections.deque()
            self._catchup_cap = _mst.CatchupCap(tuning.catchup_max_s)
            self._trim_floor = 0

        def _keep_speech_trim(self, force: bool = False) -> None:
            """Flagged path: drop quiet backlog only (amortised: re-scan only
            once the backlog grew a quiet-ceiling's worth since last time)."""
            self._trim_floor = min(self._trim_floor, self._pending.size)
            size = self._pending.size
            if size <= MIC_MAX_PENDING:
                return
            if not (force or size > speech_max
                    or size > self._trim_floor + MIC_MAX_PENDING):
                # Between re-scans: never fall through to the legacy lag cap
                # (it drops speech); send the backlog at the catch-up rate.
                self._catchup = True
                return
            kept, quiet, loud = trim_backlog_keep_speech(self._pending.take_all(), speech_max)
            self._pending.push(kept)
            self._trim_floor = kept.size
            if loud:
                logger.warning(
                    "pipecat mic: SPEECH BACKLOG CEILING hit (%s=%.1f s): "
                    "dropped %d ms of speech",
                    _mst.ENV_SPEECH_MAX_S, tuning.speech_max_s, loud * 1000 // MIC_RATE,
                )
            self._note_trim(quiet, loud)
            if kept.size > MIC_MAX_PENDING and not self._catchup:
                self._catchup = True  # speech backlog: send at the catch-up rate

        def _note_trim(self, quiet: int, loud: int) -> None:
            if quiet or loud:
                try:
                    from ..core import obs_status
                    obs_status.bump("chat_mic_resyncs")
                    if loud:
                        obs_status.bump("chat_mic_dropped_speech_ms",
                                        loud * 1000 // MIC_RATE)
                except Exception:
                    pass
            if loud:
                logger.warning(
                    "pipecat mic: lag cap dropped %d ms of speech backlog",
                    loud * 1000 // MIC_RATE,
                )
            self._quiet_skipped += quiet
            now = time.monotonic()
            if self._quiet_skipped and (
                now - self._trim_logged_at >= MIC_TRIM_LOG_INTERVAL_S
            ):
                logger.info(
                    "pipecat mic: lag cap skipped %d ms of quiet backlog",
                    self._quiet_skipped * 1000 // MIC_RATE,
                )
                self._quiet_skipped = 0
                self._trim_logged_at = now

        async def recv(self):
            """Next Opus packet, paced to real time (aiortc calls ``pack``)."""
            while not self._ready_packets:
                frame = await self.next_frame()
                if self._encoder is None:
                    # #216: child-process encoder when REACHY_PIPECAT_OPUS_PROC=1
                    # (raises if it is not running; no inline fallback).
                    proc_enc = _opus_proc.encoder_for_track()
                    self._encoder = proc_enc or (
                        OpusEncoder() if tuning.is_default_encoder()
                        else _mst.new_encoder(tuning))
                t = time.monotonic()
                payloads, ts = self._encoder.encode(frame)
                self._stats.note_encode(time.monotonic() - t)
                for i, payload in enumerate(payloads):
                    pkt = Packet(payload)
                    pkt.pts = ts + i * MIC_FRAME
                    pkt.time_base = time_base
                    self._ready_packets.append(pkt)
            pkt = self._ready_packets.popleft()
            self._returned_at = time.monotonic()
            return pkt

        async def next_frame(self):
            """Next paced 20 ms PCM frame (48 kHz mono s16)."""
            now = time.monotonic()
            stats = self._stats
            if stats is None:
                stats = self._stats = MicPacingStats(now)
            if self._returned_at is not None:
                stats.note_gap(now - self._returned_at)
            if self._t0 is None:
                self._t0 = now
            else:
                wait = self._t0 + self._ts / MIC_RATE - now
                if wait > 0:
                    await asyncio.sleep(wait)
                    stats.note_sleep(wait, time.monotonic() - now)
                elif wait < -MIC_RESYNC_S:
                    # Stalled (loop lag): resync the clock instead of bursting.
                    self._t0 = now - self._ts / MIC_RATE
                    stats.note_late(-wait, resynced=True)
                else:
                    stats.note_late(-wait, resynced=False)
            while True:
                try:
                    chunk = queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if isinstance(chunk, MicPreroll):
                    self._catchup = True
                    self._catchup_cap.start(time.monotonic())
                samples = np.frombuffer(chunk, dtype=np.int16)
                self._pending.push(np.repeat(samples, 3))
                stats.note_fed(samples.size * 3)
            if tuning.keep_speech:
                self._keep_speech_trim()
                if self._catchup and self._catchup_cap.expired(time.monotonic()):
                    self._keep_speech_trim(force=True)
                    logger.warning(
                        "pipecat mic: wake pre-roll catch-up passed %.1f s (%s); "
                        "keeping %d ms of speech backlog at %.0fx (%s=1)",
                        tuning.catchup_max_s, _mst.ENV_CATCHUP_MAX_S,
                        self._pending.size * 1000 // MIC_RATE, MIC_CATCHUP_SPEED,
                        _mst.ENV_KEEP_SPEECH,
                    )
                    self._catchup_cap.stop()
            if self._catchup:
                if not tuning.keep_speech and self._pending.size > MIC_CATCHUP_MAX_PENDING:
                    over = self._pending.size - MIC_CATCHUP_MAX_PENDING
                    self._pending.drop_front(over)
                    self._note_trim(0, over)
                if not tuning.keep_speech and self._catchup_cap.expired(time.monotonic()):
                    # #214: stale pre-roll beyond the cap is dropped (oldest first).
                    over = self._pending.size - MIC_MAX_PENDING
                    if over > 0:
                        self._pending.drop_front(over)
                        self._note_trim(0, over)
                    logger.warning(
                        "pipecat mic: wake pre-roll catch-up capped at %.1f s "
                        "(%s=%s); dropped %d ms of stale backlog",
                        tuning.catchup_max_s, _mst.ENV_CATCHUP_MAX_S,
                        tuning.catchup_max_s, max(over, 0) * 1000 // MIC_RATE,
                    )
                    self._catchup_cap.stop()  # fire once per catch-up
                if self._pending.size <= MIC_MAX_PENDING:
                    self._catchup = False
                    self._catchup_cap.stop()
                    logger.info(
                        "pipecat mic: wake pre-roll caught up (%d ms sent at %.0fx)",
                        self._catchup_sent * 1000 // MIC_RATE, MIC_CATCHUP_SPEED,
                    )
                    self._catchup_sent = 0
                else:
                    # Send the backlog faster than real time: pull the
                    # pacing clock forward by the time this frame saves.
                    self._t0 -= (MIC_FRAME / MIC_RATE) * (1.0 - 1.0 / MIC_CATCHUP_SPEED)
                    self._catchup_sent += MIC_FRAME
            elif not tuning.keep_speech and self._pending.size > MIC_MAX_PENDING:
                # Bounded: outside catch-up the backlog is trimmed every frame.
                kept, quiet, loud = trim_mic_backlog(self._pending.take_all())
                self._pending.push(kept)
                self._note_trim(quiet, loud)
            if self._pending.size >= MIC_FRAME:
                up = self._pending.pop(MIC_FRAME)
                stats.note_sent(MIC_FRAME, silent=False)
            else:
                up = np.zeros(MIC_FRAME, dtype=np.int16)
                stats.note_sent(MIC_FRAME, silent=True)
            report = stats.maybe_report(time.monotonic())
            if report:
                logger.info(report)
            frame = AudioFrame.from_ndarray(up.reshape(1, -1), format="s16", layout="mono")
            frame.sample_rate = MIC_RATE
            frame.pts = self._ts
            self._ts += MIC_FRAME
            self._returned_at = time.monotonic()
            return frame

    return PacedPcmTrack()


def session_options(
    *, voice_mode: str, persona: str = "", instructions: str = "",
    tools: list[dict] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"voice_mode": voice_mode}
    if persona:
        body["persona"] = persona
    # Issue #269: Reachy's persona and tool schemas for the server LLM.
    if instructions:
        body["instructions"] = _ptools.cap_utf8(instructions, _ptools.MAX_INSTRUCTION_BYTES)
    if tools:
        body["tools"] = list(tools)
    return body


_TOOL_HOST: Any = None


def set_tool_host(host: Any) -> None:
    """Who supplies persona/tools and runs server tool calls (or ``None``)."""
    global _TOOL_HOST
    _TOOL_HOST = host


READY_TIMEOUT_ENV = "REACHY_PIPECAT_READY_TIMEOUT_S"
DEFAULT_READY_TIMEOUT_S = 5.0
RECONNECT_ENV = "REACHY_PIPECAT_RECONNECT"
DEFAULT_RECONNECT_ATTEMPTS = 2
RECONNECT_BACKOFF_ENV = "REACHY_PIPECAT_RECONNECT_BACKOFF_S"
DEFAULT_RECONNECT_BACKOFF_S = 0.4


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


START_TIMEOUT_ENV = "REACHY_PIPECAT_START_TIMEOUT_S"
DEFAULT_START_TIMEOUT_S = 30.0


def start_timeout_s() -> float:
    """How long a conversation waits for the handshake (#205).

    Separate from ``ready_timeout_s`` (ICE connect after the answer): the
    offer POST alone took 12 s on a loaded robot. A bad value raises.
    """
    raw = (os.environ.get(START_TIMEOUT_ENV) or "").strip()
    if not raw:
        return DEFAULT_START_TIMEOUT_S
    val = float(raw)
    if val <= 0:
        raise ValueError(f"{START_TIMEOUT_ENV} must be > 0, got {raw!r}")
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
        self._preroll: collections.deque[bytes] = collections.deque()
        self._preroll_bytes = 0
        self._wake_preroll_due = False
        self.mic_feed_dropped = 0
        self._dc: Any = None
        self._dc_ping_task: asyncio.Task[None] | None = None
        self._remote_tasks: list[asyncio.Task[Any]] = []
        self._media_gen = 0
        self._ice_connected = False
        self._trickle_q: asyncio.Queue[dict[str, Any]] | None = None
        self.session_id: str | None = None
        self.pc_id: str | None = None
        self.auto_pipeline = False
        self.catalog: pipeline_catalog.PipelineCatalog | None = None
        self.failure: str | None = None
        self._phase = "discovery"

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

    def _session_body(self, *, persona: str) -> dict[str, Any]:
        host = _TOOL_HOST
        instructions, tools = "", None
        if host is not None:
            try:
                instructions = host.instructions() or ""
            except Exception:
                logger.warning("pipecat client: tool host instructions failed", exc_info=True)
            try:
                tools = host.tools() or None
            except Exception:
                logger.warning("pipecat client: tool host tools failed", exc_info=True)
        return session_options(voice_mode=vm.MODE_PIPECAT, persona=persona,
                               instructions=instructions, tools=tools)

    def _on_dc_message(self, message: Any) -> None:
        if self.auto_pipeline and isinstance(message, str) and len(message) <= 16384:
            try:
                event = json.loads(message)
            except (ValueError, RecursionError):
                event = None
            if (isinstance(event, dict) and event.get("label") == "rtvi-ai"
                    and event.get("type") == "error" and isinstance(event.get("data"), dict)):
                self.failure = "pipeline_stopped" if event["data"].get("fatal") is True else "pipeline_error"
                return
        call = _ptools.parse_function_call(message)
        if call is None:
            return
        try:
            task = asyncio.get_running_loop().create_task(
                self._run_tool_call(call), name="pipecat-tool-call",
            )
            self._remote_tasks.append(task)
        except RuntimeError:
            logger.error("pipecat client: no loop for tool call %s", call["function_name"])

    async def _run_tool_call(self, call: dict) -> None:
        name = call["function_name"]
        host = _TOOL_HOST
        if host is None:
            content = json.dumps({"ok": False, "error": "no tools on this session"})
        else:
            logger.info("pipecat client: tool call name=%s", name)
            try:
                content = await host.dispatch(name, json.dumps(call.get("args") or {}))
            except Exception as exc:
                logger.exception("pipecat client: tool %s failed", name)
                content = json.dumps({"ok": False, "error": type(exc).__name__})
        channel = self._dc
        if channel is None or getattr(channel, "readyState", "open") != "open":
            logger.warning("pipecat client: tool %s result dropped, channel closed", name)
            return
        try:
            channel.send(json.dumps(_ptools.function_call_result(call, content)))
        except Exception:
            logger.error("pipecat client: tool %s result send failed", name, exc_info=True)

    def _set_state(self, state: str) -> None:
        if state == self._state:
            return
        self._state = state
        logger.info("pipecat client: %s", state)
        try:
            from ..core import obs_status
            obs_status.note_session_state(state)
        except Exception:
            pass

    def feed(self, chunk: bytes) -> None:
        if self._closed or not chunk:
            return
        if not self._ready:
            # Keep the newest MIC_PREROLL_S while connecting/reconnecting;
            # _mark_ready sends it first so the speech onset is not lost.
            self._preroll.append(bytes(chunk))
            self._preroll_bytes += len(chunk)
            limit = int(MIC_PREROLL_S * 16000) * 2
            while self._preroll and self._preroll_bytes - len(self._preroll[0]) >= limit:
                self._preroll_bytes -= len(self._preroll.popleft())
            return
        sender = getattr(self, "_mic_sender", None)
        if sender is not None and sender.live:
            return  # #213: the conv mic reader thread feeds the sender directly
        q = self._audio
        if q is None:
            return
        try:
            q.put_nowait(bytes(chunk))
        except asyncio.QueueFull:
            self._drop_oldest_live(q)
            q.put_nowait(bytes(chunk))

    def _drop_oldest_live(self, q: "asyncio.Queue[bytes]") -> None:
        """Make room by dropping the oldest live chunk, never the wake
        pre-roll (#203); every drop is counted and logged."""
        items = []
        while not q.empty():
            items.append(q.get_nowait())
        for i, item in enumerate(items):
            if not isinstance(item, MicPreroll):
                del items[i]
                break
        else:
            items.pop(0)  # only pre-roll queued: cannot happen (one per chat)
        for item in items:
            q.put_nowait(item)
        self.mic_feed_dropped += 1
        if self.mic_feed_dropped == 1 or self.mic_feed_dropped % MIC_FEED_DROP_LOG_EVERY == 0:
            logger.warning(
                "pipecat mic: feed queue full, dropped %d oldest live chunk(s) "
                "(track not reading)",
                self.mic_feed_dropped,
            )

    async def ensure_running(self) -> None:
        url = self.base_url()
        if not url or not (enabled() or self._url_override):
            self._set_state("disabled")
            return
        if self.auto_pipeline:
            self.failure = None
        if not aiortc_available():
            if self.auto_pipeline:
                self.failure = "adapter"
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
        if self._task is not None and not self._task.done():
            if self._closed:
                await self.close()
            else:
                return
        self._closed = False
        self._stop = asyncio.Event()
        self._ice_connected = False
        # A new chat: its first live moment takes the wake buffer (#200).
        # Reconnects (_restart_session) do not, so audio is never replayed.
        self._wake_preroll_due = True
        self._audio = new_mic_queue()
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

    def _mark_ready(self) -> None:
        """Go live; queue the pre-roll (audio fed while connecting) first.

        On a chat's first connect the wake buffer (#200) covers the whole
        wake -> live window, so it replaces the conv-mic pre-roll (which is
        only its last 300 ms).
        """
        q = self._audio
        if self._wake_preroll_due:
            self._wake_preroll_due = False
            wake = wake_preroll.take()
            if wake:
                kept, skipped_ms = trim_wake_preroll(wake)
                self._preroll.clear()
                self._preroll_bytes = 0
                if q is not None and kept:
                    try:
                        q.put_nowait(MicPreroll(kept))
                    except asyncio.QueueFull:
                        logger.error("pipecat mic: wake pre-roll lost (mic queue full)")
                self._ready = True
                logger.info(
                    "pipecat mic: sent %d ms wake pre-roll on connect "
                    "(skipped %d ms quiet lead-in)",
                    len(kept) * 1000 // 32000, skipped_ms,
                )
                return
        sent = 0
        while self._preroll:
            chunk = self._preroll.popleft()
            if q is not None:
                try:
                    q.put_nowait(chunk)
                    sent += len(chunk)
                except asyncio.QueueFull:
                    break
        self._preroll.clear()
        self._preroll_bytes = 0
        self._ready = True
        if sent:
            logger.info("pipecat mic: sent %d ms pre-roll on connect", sent * 1000 // 32000)

    async def _stop_mic_sender(self) -> None:
        sender = getattr(self, "_mic_sender", None)
        self._mic_sender = None
        if sender is not None:
            if _mic_thread.get_active() is sender:
                _mic_thread.set_active(None)
            # stop() joins the send thread; keep that off the main loop.
            await asyncio.to_thread(sender.stop)

    async def close(self) -> None:
        self._closed = True
        self._ready = False
        await self._stop_mic_sender()
        self._preroll.clear()
        self._preroll_bytes = 0
        self._stop.set()
        self._begin_media_generation()
        remotes = list(self._remote_tasks)
        self._remote_tasks = []
        for remote in remotes:
            if remote is not None and not remote.done():
                remote.cancel()
                try:
                    await remote
                except (asyncio.CancelledError, Exception):
                    pass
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

    async def _close_owned_task(self, task: asyncio.Task[None]) -> None:
        # An emergency callback queued on a slow loop must not close a new chat.
        if self._task is task:
            await self.close()

    def force_close_from_guardian(self) -> None:
        """Bounded emergency stop for a conversation loop that failed to exit.

        Stop the independent mic sender even if asyncio is unresponsive, and
        schedule the peer close on its owning loop. A frozen loop cannot be
        safely driven from another thread: log that failure rather than claim
        the transport was closed. Never close a replacement session.
        The cooperative sender stop gets at most 0.35s, and the owning loop
        gets at most 0.4s of the shared 0.75s budget. A sender that ignores
        its timeout cannot be forcibly terminated in Python.
        """
        from concurrent.futures import TimeoutError as FutureTimeout

        deadline = time.monotonic() + 0.75
        self.request_close()
        sender = getattr(self, "_mic_sender", None)
        if sender is not None:
            try:
                if _mic_thread.get_active() is sender:
                    _mic_thread.set_active(None)
                sender.stop(timeout=min(0.35, max(0.0, deadline - time.monotonic())))
                if not sender.thread_alive() and self._mic_sender is sender:
                    self._mic_sender = None
                elif sender.thread_alive():
                    logger.error("pipecat emergency: mic sender still alive")
            except Exception:
                logger.exception("pipecat emergency: mic sender stop failed")

        task = self._task
        if task is None:
            return
        coro = self._close_owned_task(task)
        try:
            loop = task.get_loop()
            if not loop.is_running():
                logger.error("pipecat emergency: owner event loop not running")
                coro.close()
                return
            future = asyncio.run_coroutine_threadsafe(coro, loop)
            try:
                future.result(timeout=min(0.4, max(0.0, deadline - time.monotonic())))
            except FutureTimeout:
                logger.error("pipecat emergency: owner loop unresponsive; close pending")
        except Exception:
            coro.close()
            logger.exception("pipecat emergency: could not schedule peer close")

    def request_close(self) -> None:
        self._closed = True
        self._ready = False
        try:
            self._stop.set()
        except Exception:
            pass
        self._set_state("closed")

    def _begin_media_generation(self) -> int:
        self._media_gen += 1
        return self._media_gen

    def note_drop(self, reason: str) -> None:
        """Unexpected media/ICE drop. Leaves the client reopenable.

        A close we initiated (``close`` / hang-up / shutdown) is not a
        drop — log INFO and leave the session closed.
        """
        if self._closed:
            logger.info(
                "pipecat client: local close (%s); not a drop", reason,
            )
            return
        logger.error("pipecat client: media drop (%s)", reason)
        try:
            from ..core import obs_status
            obs_status.bump("drops")
        except Exception:
            pass
        self._ready = False
        try:
            self._stop.set()
        except Exception:
            pass
        self._set_state("disconnected")

    def _bind_peer_state_logs(self, peer: Any) -> None:
        on = getattr(peer, "on", None)
        if on is None:
            return

        @peer.on("connectionstatechange")
        def _on_cs(*_a: Any) -> None:
            state = getattr(peer, "connectionState", "?")
            logger.info("pipecat client: connectionState=%s", state)
            if state == "connected":
                self._ice_connected = True
            if state in ("failed", "closed", "disconnected"):
                if self._closed:
                    logger.info(
                        "pipecat client: connectionState=%s after local close",
                        state,
                    )
                    return
                self.note_drop(f"connectionState={state}")

        @peer.on("iceconnectionstatechange")
        def _on_ice(*_a: Any) -> None:
            state = getattr(peer, "iceConnectionState", "?")
            logger.info("pipecat client: iceConnectionState=%s", state)
            if state in ("connected", "completed"):
                self._ice_connected = True
            if state in ("failed", "closed", "disconnected"):
                if self._closed:
                    logger.info(
                        "pipecat client: iceConnectionState=%s after local close",
                        state,
                    )
                    return
                self.note_drop(f"iceConnectionState={state}")

        @peer.on("icegatheringstatechange")
        def _on_g(*_a: Any) -> None:
            logger.info(
                "pipecat client: iceGatheringState=%s",
                getattr(peer, "iceGatheringState", "?"),
            )

    async def _consume_remote(
        self, track: Any, *, generation: int | None = None,
    ) -> None:
        gen = self._media_gen if generation is None else int(generation)
        while not self._closed:
            if gen != self._media_gen:
                return
            try:
                frame = await asyncio.wait_for(track.recv(), timeout=0.5)
            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                raise
            except Exception:
                if self._closed:
                    logger.info(
                        "pipecat client: remote track ended after local close"
                    )
                    break
                if gen != self._media_gen:
                    logger.info(
                        "pipecat client: remote track ended (stale generation)"
                    )
                    break
                logger.error("pipecat client: remote track ended", exc_info=True)
                if gen == self._media_gen:
                    self.note_drop("remote track ended")
                break
            try:
                pcm = remote_frame_to_mono_s16(frame)
                sr = int(getattr(frame, "sample_rate", 48000) or 48000)
                self.push_remote_pcm(pcm.tobytes(), sr)
            except Exception:
                logger.debug("pipecat client: remote frame skipped", exc_info=True)

    def _reconnect_attempts(self) -> int:
        raw = (os.environ.get(RECONNECT_ENV) or "").strip()
        if not raw:
            return DEFAULT_RECONNECT_ATTEMPTS
        try:
            return max(0, int(raw))
        except ValueError:
            return DEFAULT_RECONNECT_ATTEMPTS

    def _reconnect_backoff_s(self) -> float:
        raw = (os.environ.get(RECONNECT_BACKOFF_ENV) or "").strip()
        if not raw:
            return DEFAULT_RECONNECT_BACKOFF_S
        try:
            return max(0.0, float(raw))
        except ValueError:
            return DEFAULT_RECONNECT_BACKOFF_S

    async def _restart_session(self) -> bool:
        if self._closed:
            return False
        await self.close()
        self._closed = False
        self._ready = False
        self._ice_connected = False
        self._stop = asyncio.Event()
        self._audio = new_mic_queue()
        self._remote = asyncio.Queue(maxsize=50)
        self._task = asyncio.get_running_loop().create_task(
            self._run(), name="pipecat-webrtc",
        )
        return await self.wait_until_ready()

    async def wait_until_ready(self, timeout: float | None = None) -> bool:
        """Wait until ready while the handshake is alive; fail fast on a dead
        session; log an ERROR when the start timeout runs out (#205)."""
        limit = start_timeout_s() if timeout is None else float(timeout)
        if self.ready:
            return True
        if self.state in ("disconnected", "disabled"):
            return False
        if limit <= 0:
            return bool(self.ready)
        deadline = time.monotonic() + limit
        while time.monotonic() < deadline:
            if self.ready:
                return True
            if self.state in ("disconnected", "disabled"):
                return False
            await asyncio.sleep(0.05)
        if self.ready:
            return True
        logger.error(
            "pipecat client: not ready after %.1f s (state=%s); "
            "raise %s if the server is slow", limit, self.state, START_TIMEOUT_ENV,
        )
        return False

    async def reconnect_after_drop(self) -> bool:
        """Bounded reopen after an unexpected drop. Logs each attempt."""
        if self._closed:
            return False
        attempts = self._reconnect_attempts()
        backoff = self._reconnect_backoff_s()
        for i in range(attempts):
            logger.error(
                "pipecat client: reconnect %s/%s after drop",
                i + 1, attempts,
            )
            if backoff and i:
                await asyncio.sleep(backoff * (2 ** (i - 1)))
            try:
                if await self._restart_session():
                    logger.info("pipecat client: reconnect succeeded")
                    return True
            except Exception:
                logger.exception("pipecat client: reconnect attempt failed")
        logger.error(
            "pipecat client: reconnect exhausted (%s attempts)", attempts,
        )
        return False

    async def _run(self) -> None:
        try:
            await self._session()
        except asyncio.CancelledError:
            self._set_state("closed")
            raise
        except Exception:
            if self.auto_pipeline:
                self.failure = self._phase
            logger.exception("pipecat client: session failed")
            self._ready = False
            self._set_state("disconnected")

    async def _patch_ice(
        self, http: Any, base: str, candidates: list[dict[str, Any]],
    ) -> None:
        if not self.pc_id:
            return
        real = [
            dict(c) for c in candidates
            if should_trickle_ice(c, ice_connected=self._ice_connected)
        ]
        if not real:
            return
        resp = await http.patch(
            urljoin(base + "/", "api/offer"),
            json={"pc_id": self.pc_id, "candidates": real},
        )
        if resp.status_code != 200:
            raise RuntimeError(f"PATCH /api/offer HTTP {resp.status_code}")

    async def _session(self) -> None:
        base = self.base_url()
        if not base:
            self._set_state("disabled")
            return
        auto = self.auto_pipeline
        self.catalog = None
        self.failure = None
        self._phase = "discovery"
        pt.make_transport(vm.TRANSPORT_SMALLWEBRTC if auto else vm.pipecat_transport_name(), base_url=base)
        self._set_state("connecting")
        timeout = httpx.Timeout(connect=2.0, read=8.0, write=4.0, pool=2.0)
        policy = {"trust_env": False, "follow_redirects": False} if auto else {}
        async with httpx.AsyncClient(timeout=timeout, **policy) as http:
            if auto:
                catalog = await pipeline_catalog.discover(http, base)
            else:
                status = await http.get(urljoin(base + "/", "status"))
                body = status.json()
                if "webrtc" not in (body.get("transports") or []):
                    raise RuntimeError("runner does not list webrtc")
                catalog = None
            self._phase = "signaling"
            persona = ""
            try:
                from ..identity.personas import current_persona
                persona = current_persona().id
            except Exception:
                persona = ""
            options = self._session_body(persona=persona)
            started = await http.post(
                urljoin(base + "/", "start"),
                json={"transport": "webrtc", "body": options},
            )
            if started.status_code != 200:
                raise RuntimeError(f"POST /start HTTP {started.status_code}")
            start_body = started.json()
            self.session_id = start_body.get("sessionId")
            ice = [] if auto else ice_servers_from_start(start_body)

            pc = _new_peer_connection(ice)
            self._pc = pc
            self._ice_connected = False
            ice_candidates: list[dict[str, Any]] = []
            self._begin_media_generation()
            self._bind_peer_state_logs(pc)
            on = getattr(pc, "on", None)
            if on is not None:
                @pc.on("icecandidate")
                def _on_ice(candidate):
                    payload = ice_candidate_dict(candidate)
                    if should_trickle_ice(payload, ice_connected=self._ice_connected):
                        ice_candidates.append(payload)

                @pc.on("track")
                def _on_track(track):
                    if getattr(track, "kind", None) != "audio":
                        return
                    try:
                        task = asyncio.get_running_loop().create_task(
                            self._consume_remote(
                                track, generation=self._media_gen,
                            ),
                            name="pipecat-remote-audio",
                        )
                        self._remote_tasks.append(task)
                    except Exception:
                        logger.error("pipecat client: remote track skip", exc_info=True)

            if self._audio is None:
                raise RuntimeError("pipecat mic queue missing")
            try:
                if _mic_thread.enabled():
                    # #213: pacing + Opus on a dedicated thread, live mic fed
                    # from the conv mic reader thread; no inline fallback.
                    await self._stop_mic_sender()
                    sender = _mic_thread.ThreadedMicSender()
                    sender.start()
                    sender.live_fn = lambda: self._ready and not self._closed
                    self._mic_sender = sender
                    self._audio = sender.input
                    _mic_thread.set_active(sender)
                    track = sender.track()
                else:
                    track = _new_mic_track(self._audio)
                add_tr = getattr(pc, "addTransceiver", None)
                if add_tr is not None:
                    transceiver = add_tr(track, direction="sendrecv")
                    if transceiver is not None:
                        prefer_opus(transceiver)
                else:
                    adder = getattr(pc, "addTrack", None)
                    if adder is None:
                        raise RuntimeError("peer connection cannot attach audio")
                    adder(track)
            except Exception:
                logger.error("pipecat client: mic track attach failed", exc_info=True)
                raise RuntimeError("pipecat mic track attach failed")

            try:
                self._dc = attach_data_channel(
                    pc,
                    on_open=lambda: self._start_data_channel_ping(self._dc),
                    on_message=self._on_dc_message,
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
            await wait_local_description_applied(pc)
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
            await self._patch_ice(http, base, list(ice_candidates))
            ice_candidates.clear()
            self._phase = "media"
            if not await wait_peer_connected(pc, self._stop, ready_timeout_s()):
                raise RuntimeError("peer connection did not become connected")
            self._ice_connected = True
            # #204: drain/size the ICE UDP sockets (env-gated; off by default).
            from . import udp_tuning
            udp_tuning.tune_peer_connection(pc)
            leftover = getattr(pc, "_ice_gather_task", None)
            if leftover is not None and not leftover.done():
                leftover.cancel()
                logger.info(
                    "pipecat client: cancelled leftover ICE gather after connect"
                )
        self.catalog = catalog
        self._phase = "connection"
        self._mark_ready()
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


# Mic frames arrive every 20 ms; settings need not be re-read per frame
# (see core.throttled_check). ensure_running still checks fresh.
from ..core import user_settings as _user_settings
from ..core.throttled_check import ThrottledCheck as _ThrottledCheck

_FEED_GATE = _ThrottledCheck(
    lambda: enabled(), interval_s=0.5, epoch=_user_settings.generation)


def feed(chunk: bytes) -> None:
    try:
        if not _FEED_GATE():
            return
        get_client().feed(chunk)
    except Exception:
        logger.debug("pipecat client: feed failed", exc_info=True)


async def wait_until_ready(timeout: float | None = None) -> bool:
    """Poll the live client until ``ready`` or the timeout elapses.

    ``ensure_running`` only starts the handshake task. A conversation
    must wait here so a client that connects a moment later is used
    instead of a sticky fallback. A session already ``disconnected`` or
    ``disabled`` returns False immediately — do not sit in a dead chat.
    """
    client = get_client()
    inst = getattr(client, "wait_until_ready", None)
    if callable(inst):
        try:
            return bool(await inst(timeout))
        except TypeError:
            pass
    limit = start_timeout_s() if timeout is None else float(timeout)
    if getattr(client, "ready", False):
        return True
    if getattr(client, "state", "") in ("disconnected", "disabled"):
        return False
    if limit <= 0:
        return bool(getattr(client, "ready", False))
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        if getattr(client, "ready", False):
            return True
        if getattr(client, "state", "") in ("disconnected", "disabled"):
            return False
        await asyncio.sleep(0.05)
    return bool(getattr(client, "ready", False))


async def start_for_conversation(*, auto: bool = False) -> None:
    try:
        if not enabled():
            return
        client = get_client()
        client.auto_pipeline = auto
        await client.ensure_running()
    except Exception:
        logger.exception("pipecat client: start failed")


async def stop_for_conversation() -> None:
    try:
        await get_client().close()
    except Exception:
        logger.exception("pipecat client: stop failed")


def force_close_from_guardian() -> None:
    """Timeout-only close. Do not create a client during sleep."""
    client = _CLIENT
    if client is not None:
        client.force_close_from_guardian()


def close_from_guardian() -> None:
    """Sleep / hang-up hook. Sync, non-blocking, never raises."""
    try:
        get_client().request_close()
    except Exception:
        logger.error("pipecat client: guardian close failed", exc_info=True)
