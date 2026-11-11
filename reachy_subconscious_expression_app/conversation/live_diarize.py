"""Live NeMo diarize sidecar for Reachy voice (LAN WebSocket).

Unset ``REACHY_DIARIZE_DISCOVERY_URL`` leaves the feature off — no connect,
no extra mic work, moss STT unchanged.

When set, POST that URL (example ``http://<diarize-host>:7861/connect``)
and stream the existing 16 kHz / 20 ms mic tee over the returned WebSocket
using Pipecat protobuf frames. The conversation pipeline owns the one
allowed client; the web UI must not connect.

Integration decision (lowest-latency, no turn-timing regression):
moss STT still owns the turn text and when the LLM starts. NeMo never
blocks a turn. At commit we attach the latest **final** NeMo speaker id
as ``Speaker N:`` on the moss text. NeMo wording is not substituted.
Interim revisions are stored once (overwritten) and never become turns.
Labels are session-temporary and may renumber after a reset.

Privacy: stream only while a conversation is allowed (after wake / wave
into chat). Never while SLEEPING, Statue rest or idle. Never write the
room mic to disk. Close the socket on sleep and at conversation end.

Robustness: failed discovery, an unavailable service, a disconnect or
shutdown must not block or crash the pipeline. Exponential reconnect
backoff; log once per state change.

Verified for 2- and 3-speaker audio only — do not claim more.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import time
import uuid
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional

from . import pipecat_codec

logger = logging.getLogger(__name__)

DISCOVERY_ENV = "REACHY_DIARIZE_DISCOVERY_URL"
SAMPLE_RATE = 16000
NUM_CHANNELS = 1
CHUNK_MS = 20
CHUNK_SAMPLES = 320
CHUNK_BYTES = 640
RTVI_LABEL = "rtvi-ai"
RTVI_VERSION = "1.1.0"
CLIENT_ABOUT = {
    "library": "reachy-subconscious-expression-app",
    "library_version": "0.0.1",
    "platform": "python",
}
# Stale finals are not applied to a later moss turn.
FINAL_STALE_S = 5.0
# ~1 s of 20 ms frames; drop oldest rather than grow.
AUDIO_QUEUE_MAX = 50
# Recent finals kept in memory (bounded; labels only need the latest).
FINALS_MAX = 64
BACKOFF_INITIAL_S = 0.5
BACKOFF_CAP_S = 30.0
BACKOFF_FACTOR = 2.0
DISCOVERY_CONNECT_S = 1.0
DISCOVERY_READ_S = 2.0

_SPEAKER_TAG = re.compile(r"^\s*<speaker_(\d+)>\s*", re.IGNORECASE)

DiscoverFn = Callable[[str], Awaitable[str | None]]
ConnectFn = Callable[[str], Awaitable[Any]]
SleepFn = Callable[[float], Awaitable[None]]
NowFn = Callable[[], float]


def discovery_url() -> str | None:
    """Full POST URL, or ``None`` when the feature is off.

    Example (do not commit a real host): ``http://<diarize-host>:7861/connect``.
    """
    raw = (os.environ.get(DISCOVERY_ENV) or "").strip()
    return raw or None


def diarize_enabled() -> bool:
    """May the live NeMo sidecar run?

    The env flag (``REACHY_DIARIZE_DISCOVERY_URL`` set) AND
    ``processing_scope``: off in ``device`` scope even if the URL is set;
    ``lan`` scope needs a LAN URL. Every stage asks this one function.
    """
    url = discovery_url()
    if url is None:
        return False
    try:
        from ..core.processing_scope import allows_url
        return bool(allows_url("diarize", url))
    except Exception:
        return False


def enabled() -> bool:
    """Alias of :func:`diarize_enabled`."""
    return diarize_enabled()


def parse_speaker_tag(text: str) -> tuple[int | None, str]:
    """Split a leading ``<speaker_N>`` from display text.

    ``'<speaker_1> I checked the numbers.'`` → ``(1, 'I checked the numbers.')``.
    No tag, tag-only, whitespace and multi-digit ids are handled.
    """
    raw = text if isinstance(text, str) else ""
    match = _SPEAKER_TAG.match(raw)
    if not match:
        return None, raw.strip()
    speaker_id = int(match.group(1))
    rest = raw[match.end():].strip()
    return speaker_id, rest


def downmix_to_mono_s16le(pcm: bytes, channels: int) -> bytes:
    """Average interleaved s16le channels into one mixed mono stream."""
    if not pcm:
        return b""
    try:
        ch = int(channels)
    except (TypeError, ValueError):
        ch = 1
    if ch <= 1:
        return bytes(pcm)
    import array

    samples = array.array("h")
    samples.frombytes(pcm)
    if len(samples) < ch:
        return b""
    n = (len(samples) // ch) * ch
    out = array.array("h")
    for i in range(0, n, ch):
        frame = samples[i : i + ch]
        out.append(int(sum(frame) // len(frame)))
    return out.tobytes()


def resample_pcm16_mono(pcm: bytes, src_rate: int, dst_rate: int = SAMPLE_RATE) -> bytes:
    """Linear-interpolate mono s16le to ``dst_rate``."""
    if not pcm:
        return b""
    try:
        src = int(src_rate)
        dst = int(dst_rate)
    except (TypeError, ValueError):
        return bytes(pcm)
    if src <= 0 or dst <= 0 or src == dst:
        return bytes(pcm)
    # Vectorised: this runs per 20 ms reply frame on the conv asyncio loop,
    # which also answers WebRTC consent checks, so no per-sample Python loop.
    # Same arithmetic as the scalar form (and np.rint == round, half-to-even).
    import numpy as np

    samples = np.frombuffer(pcm[: len(pcm) - (len(pcm) % 2)], dtype="<i2")
    if not samples.size:
        return b""
    n_out = max(1, int(round(samples.size * dst / src)))
    if n_out == 1:
        return samples[:1].tobytes()
    last = samples.size - 1
    scale = last / (n_out - 1)
    pos = np.arange(n_out, dtype=np.float64) * scale
    lo = pos.astype(np.int64)
    hi = np.minimum(lo + 1, last)
    frac = pos - lo
    s64 = samples.astype(np.float64)
    val = s64[lo] * (1.0 - frac) + s64[hi] * frac
    return np.rint(np.clip(val, -32768, 32767)).astype("<i2").tobytes()


def to_pcm16_mono_16k(
    pcm: bytes,
    *,
    sample_rate: int,
    channels: int = 1,
) -> bytes:
    """Downmix then resample to 16 kHz mono s16le."""
    mono = downmix_to_mono_s16le(pcm, channels)
    return resample_pcm16_mono(mono, sample_rate, SAMPLE_RATE)


class PcmChunker:
    """Split PCM into 20 ms / 640-byte frames; leftover stays buffered."""

    def __init__(self, chunk_bytes: int = CHUNK_BYTES) -> None:
        self.chunk_bytes = int(chunk_bytes)
        self._buf = bytearray()

    def push(self, data: bytes) -> list[bytes]:
        if not data:
            return []
        self._buf.extend(data)
        out: list[bytes] = []
        n = self.chunk_bytes
        while len(self._buf) >= n:
            out.append(bytes(self._buf[:n]))
            del self._buf[:n]
        return out

    def leftover(self) -> bytes:
        return bytes(self._buf)

    def clear(self) -> None:
        self._buf.clear()


def client_ready_message(msg_id: str | None = None) -> dict[str, Any]:
    """RTVI client-ready envelope. Send this before any audio."""
    about = dict(CLIENT_ABOUT)
    about["platform_version"] = sys.version.split()[0]
    return {
        "label": RTVI_LABEL,
        "type": "client-ready",
        "id": msg_id or uuid.uuid4().hex,
        "data": {
            "version": RTVI_VERSION,
            "about": about,
        },
    }


@dataclass
class DiarizeUtterance:
    speaker_id: int | None
    text: str
    timestamp: str | None
    final: bool
    recv_mono: float


def _utterance_from_rtvi(data: dict[str, Any], *, now: float) -> DiarizeUtterance | None:
    if not isinstance(data, dict):
        return None
    raw_text = data.get("text")
    if raw_text is None:
        return None
    speaker_id, text = parse_speaker_tag(str(raw_text))
    ts = data.get("timestamp")
    return DiarizeUtterance(
        speaker_id=speaker_id,
        text=text,
        timestamp=None if ts is None else str(ts),
        final=bool(data.get("final")),
        recv_mono=now,
    )


class LiveDiarizeClient:
    """One app-side WebSocket client; fan-out is in-process only."""

    def __init__(
        self,
        *,
        discovery: str | None = None,
        discover_fn: DiscoverFn | None = None,
        connect_fn: ConnectFn | None = None,
        sleep_fn: SleepFn | None = None,
        now_fn: NowFn | None = None,
    ) -> None:
        self._discovery_override = discovery
        self._discover_fn = discover_fn
        self._connect_fn = connect_fn
        self._sleep_fn = sleep_fn
        self._now = now_fn or time.monotonic
        self._allowed = False
        self._closed = True
        self._ready = False
        self._state = "closed"
        self._task: asyncio.Task[None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ws: Any = None
        self._audio: asyncio.Queue[bytes] | None = None
        self._send_id = 0
        self._backoff_s = BACKOFF_INITIAL_S
        self._interim: DiarizeUtterance | None = None
        self._latest_final: DiarizeUtterance | None = None
        self._finals: list[DiarizeUtterance] = []

    @property
    def state(self) -> str:
        return self._state

    @property
    def ready(self) -> bool:
        return self._ready and self._allowed

    @property
    def allowed(self) -> bool:
        return self._allowed

    def discovery(self) -> str | None:
        if self._discovery_override is not None:
            raw = (self._discovery_override or "").strip()
            return raw or None
        return discovery_url()

    def allow(self) -> None:
        self._allowed = True
        self._closed = False

    def deny(self) -> None:
        self._allowed = False
        self._ready = False
        self._clear_audio()

    def _set_state(self, state: str) -> None:
        if state == self._state:
            return
        self._state = state
        logger.info("live diarize: %s", state)

    def _clear_audio(self) -> None:
        q = self._audio
        if q is None:
            return
        try:
            while True:
                q.get_nowait()
        except Exception:
            pass

    def reset_transcripts(self) -> None:
        self._interim = None
        self._latest_final = None
        self._finals.clear()

    def handle_rtvi(self, message: dict[str, Any]) -> DiarizeUtterance | None:
        """Ingest one RTVI envelope. Interim revisions overwrite; finals append once."""
        if not isinstance(message, dict):
            return None
        if message.get("label") not in (None, RTVI_LABEL):
            return None
        if str(message.get("type") or "") != "user-transcription":
            return None
        data = message.get("data")
        if not isinstance(data, dict):
            return None
        utt = _utterance_from_rtvi(data, now=self._now())
        if utt is None:
            return None
        if utt.final:
            self._interim = None
            self._latest_final = utt
            self._finals.append(utt)
            if len(self._finals) > FINALS_MAX:
                del self._finals[: len(self._finals) - FINALS_MAX]
        else:
            self._interim = utt
        return utt

    def ingest_frame(self, raw: bytes) -> DiarizeUtterance | None:
        try:
            decoded = pipecat_codec.decode_frame(raw)
        except Exception:
            logger.debug("live diarize: bad frame", exc_info=True)
            return None
        env = pipecat_codec.rtvi_message_from_frame(decoded)
        if env is None:
            return None
        return self.handle_rtvi(env)

    def latest_final(self) -> DiarizeUtterance | None:
        return self._latest_final

    def latest_interim(self) -> DiarizeUtterance | None:
        return self._interim

    def final_turns(self) -> list[DiarizeUtterance]:
        return list(self._finals)

    def label_user_turn(self, moss_text: str) -> tuple[str, dict[str, Any]]:
        """Prefix moss text with ``Speaker N:`` from the latest final. Never waits."""
        text = moss_text if isinstance(moss_text, str) else ""
        meta: dict[str, Any] = {
            "speaker_id": None,
            "timestamp": None,
            "final": False,
            "age_ms": None,
            "used": False,
        }
        utt = self._latest_final
        if utt is None or not utt.final or utt.speaker_id is None:
            return text, meta
        age_s = max(0.0, self._now() - float(utt.recv_mono))
        age_ms = int(round(age_s * 1000))
        meta.update(
            speaker_id=utt.speaker_id,
            timestamp=utt.timestamp,
            final=True,
            age_ms=age_ms,
        )
        if age_s > FINAL_STALE_S:
            return text, meta
        prefix = f"Speaker {utt.speaker_id}: "
        labeled = text if text.startswith(prefix) else prefix + text
        meta["used"] = True
        return labeled, meta

    def feed(self, chunk: bytes) -> None:
        """Tee one 20 ms frame. No-op unless a live conversation is allowed."""
        if not self._allowed or self._closed or not chunk:
            return
        if not self.discovery():
            return
        q = self._audio
        if q is None:
            return
        try:
            q.put_nowait(bytes(chunk))
        except asyncio.QueueFull:
            try:
                q.get_nowait()
            except Exception:
                return
            try:
                q.put_nowait(bytes(chunk))
            except Exception:
                return
        except Exception:
            return

    async def ensure_running(self) -> None:
        if not self.discovery():
            self._set_state("disabled")
            return
        self._closed = False
        self._allowed = True
        if self._task is not None and not self._task.done():
            return
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._audio = asyncio.Queue(maxsize=AUDIO_QUEUE_MAX)
        self._task = self._loop.create_task(self._run(), name="live-diarize")

    def request_close(self) -> None:
        """Sync close for the guardian thread. Never blocks, never raises."""
        self._allowed = False
        self._closed = True
        self._ready = False
        self._ws = None
        self._clear_audio()
        task = self._task
        loop = self._loop
        if task is not None and not task.done():
            try:
                if loop is not None and loop.is_running():
                    loop.call_soon_threadsafe(task.cancel)
                else:
                    task.cancel()
            except Exception:
                pass
        self._set_state("closed")

    async def close(self) -> None:
        self.request_close()
        task = self._task
        if task is not None and not task.done():
            try:
                await asyncio.shield(task)
            except (asyncio.CancelledError, Exception):
                pass
        self._task = None
        self._ws = None
        self._ready = False
        self._audio = None

    async def _run(self) -> None:
        self._backoff_s = BACKOFF_INITIAL_S
        try:
            while not self._closed:
                if not self._allowed:
                    self._set_state("closed")
                    return
                url = self.discovery()
                if not url:
                    self._set_state("disabled")
                    return
                ws_url = await self._discover(url)
                if self._closed or not self._allowed:
                    return
                if not ws_url:
                    await self._backoff()
                    continue
                try:
                    await self._session(ws_url)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.debug("live diarize: session error", exc_info=True)
                    if self._state != "disconnected":
                        self._set_state("disconnected")
                self._ready = False
                self._ws = None
                self._clear_audio()
                if self._closed or not self._allowed:
                    return
                await self._backoff()
        except asyncio.CancelledError:
            self._set_state("closed")
            raise
        finally:
            self._ready = False
            self._ws = None

    async def _discover(self, url: str) -> str | None:
        self._set_state("connecting")
        fn = self._discover_fn or _http_discover
        try:
            ws_url = await fn(url)
        except asyncio.CancelledError:
            raise
        except Exception:
            self._set_state("discovery_failed")
            return None
        if not ws_url:
            self._set_state("discovery_failed")
            return None
        raw = str(ws_url).strip()
        if not raw.startswith(("ws://", "wss://")):
            self._set_state("discovery_failed")
            return None
        return raw

    async def _session(self, ws_url: str) -> None:
        connect = self._connect_fn or _ws_connect
        ws = await connect(ws_url)
        self._ws = ws
        try:
            ready = pipecat_codec.encode_message_frame(client_ready_message())
            await ws.send(ready)
            self._ready = True
            self._set_state("connected")
            self._backoff_s = BACKOFF_INITIAL_S
            send = asyncio.create_task(self._send_loop(ws), name="live-diarize-send")
            recv = asyncio.create_task(self._recv_loop(ws), name="live-diarize-recv")
            done, pending = await asyncio.wait(
                {send, recv}, return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            for task in done:
                exc = task.exception() if not task.cancelled() else None
                if exc is not None and not isinstance(exc, asyncio.CancelledError):
                    raise exc
        finally:
            self._ready = False
            closer = getattr(ws, "close", None)
            if closer is not None:
                try:
                    result = closer()
                    if asyncio.iscoroutine(result):
                        await result
                except Exception:
                    pass
            if not self._closed and self._allowed:
                self._set_state("disconnected")

    async def _send_loop(self, ws: Any) -> None:
        q = self._audio
        if q is None:
            return
        while not self._closed and self._allowed:
            chunk = await q.get()
            if not self._allowed or not self._ready:
                continue
            self._send_id += 1
            payload = pipecat_codec.encode_audio_raw_frame(
                chunk,
                sample_rate=SAMPLE_RATE,
                num_channels=NUM_CHANNELS,
                frame_id=self._send_id,
            )
            await ws.send(payload)

    async def _recv_loop(self, ws: Any) -> None:
        async for raw in ws:
            if self._closed:
                return
            if isinstance(raw, str):
                try:
                    message = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(message, dict):
                    self.handle_rtvi(message)
                continue
            if isinstance(raw, (bytes, bytearray)):
                self.ingest_frame(bytes(raw))

    async def _backoff(self) -> None:
        delay = min(self._backoff_s, BACKOFF_CAP_S)
        self._backoff_s = min(self._backoff_s * BACKOFF_FACTOR, BACKOFF_CAP_S)
        sleeper = self._sleep_fn or asyncio.sleep
        try:
            await sleeper(delay)
        except asyncio.CancelledError:
            raise


async def _http_discover(url: str) -> str | None:
    import httpx

    timeout = httpx.Timeout(
        connect=DISCOVERY_CONNECT_S,
        read=DISCOVERY_READ_S,
        write=2.0,
        pool=1.0,
    )
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(url, content=b"")
        if resp.status_code != 200:
            return None
        body = resp.json()
    if not isinstance(body, dict):
        return None
    raw = body.get("ws_url")
    return str(raw).strip() if raw else None


async def _ws_connect(ws_url: str) -> Any:
    from websockets.asyncio.client import connect

    # compression=None: the payload is raw PCM, which deflate cannot shrink, and
    # deflating it per frame costs conv-loop CPU that WebRTC consent needs.
    return await connect(
        ws_url, max_size=2 ** 20, open_timeout=3.0, compression=None,
    )


_CLIENT: LiveDiarizeClient | None = None


def get_client() -> LiveDiarizeClient:
    global _CLIENT
    if _CLIENT is None:
        _CLIENT = LiveDiarizeClient()
    return _CLIENT


def reset_for_tests() -> None:
    global _CLIENT
    client = _CLIENT
    _CLIENT = None
    if client is None:
        return
    client.request_close()


def allow_streaming() -> None:
    get_client().allow()


def deny_streaming() -> None:
    get_client().deny()


def is_streaming_allowed() -> bool:
    return get_client().allowed


# Per-frame tee: consult diarize_enabled at most every 0.5 s (see
# core.throttled_check). start_for_conversation still checks fresh.
from ..core import user_settings as _user_settings
from ..core.throttled_check import ThrottledCheck as _ThrottledCheck

_FEED_GATE = _ThrottledCheck(
    lambda: diarize_enabled(), interval_s=0.5, epoch=_user_settings.generation)


def feed(chunk: bytes) -> None:
    """Pipeline tee. Never raises; no-op when the feature is off or asleep."""
    try:
        if not _FEED_GATE():
            return
        get_client().feed(chunk)
    except Exception:
        logger.debug("live diarize: feed failed", exc_info=True)


def latest_final() -> DiarizeUtterance | None:
    return get_client().latest_final()


def label_user_turn(moss_text: str) -> tuple[str, dict[str, Any]]:
    """Attach a session speaker label to moss STT text. Never waits."""
    try:
        if not diarize_enabled():
            return moss_text, {
                "speaker_id": None,
                "timestamp": None,
                "final": False,
                "age_ms": None,
                "used": False,
            }
        return get_client().label_user_turn(moss_text)
    except Exception:
        logger.debug("live diarize: label failed", exc_info=True)
        return moss_text, {
            "speaker_id": None,
            "timestamp": None,
            "final": False,
            "age_ms": None,
            "used": False,
        }


async def start_for_conversation() -> None:
    """Allow streaming and start the one app-side client. Never raises."""
    try:
        client = get_client()
        client.allow()
        if not diarize_enabled():
            return
        await client.ensure_running()
    except Exception:
        logger.debug("live diarize: start failed", exc_info=True)


async def stop_for_conversation() -> None:
    """Deny streaming and close the socket. Never raises."""
    try:
        await get_client().close()
    except Exception:
        logger.debug("live diarize: stop failed", exc_info=True)


def close_from_guardian() -> None:
    """Sleep / hang-up hook. Sync, non-blocking, never raises."""
    try:
        get_client().request_close()
    except Exception:
        logger.debug("live diarize: guardian close failed", exc_info=True)
