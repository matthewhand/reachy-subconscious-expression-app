"""Haru-4B full-duplex dialogue client for speech.cpp ``/v1/dialogue`` (issue #273).

Protocol (speech.cpp docs/server.md, "Conversations"):

1. open the WebSocket; send ``{"type":"start","sample_rate":24000, ...}``
   with the character card / steering options (``haru_config``);
2. wait for ``{"type":"started","sample_rate":24000,"frame_samples":3200}``;
3. stream binary mono PCM16 LE at 24 kHz (3,200-sample frames, ~133 ms)
   while reading replies concurrently: an initial audio frame, then one frame
   per frame heard, plus optional ``{"type":"text"}`` events;
4. teardown: ``{"type":"hang_up"}`` then read ``{"type":"end"}``.

One conversation at a time: a second is refused with HTTP 409
(``conversation_in_progress``) - reported as ``last_error == "busy"``.
``error`` events (e.g. ``max_seconds`` reached) close the session.

Mic input arrives as 20 ms 16 kHz frames from the local pipeline; it is
resampled to 24 kHz and cut into exact 3,200-sample frames. Both directions
are bounded: the send queue drops its oldest frame when full, the playback
queue drops its oldest reply frame. ``feed(..., mute=True)`` sends silence
(keeps Haru's one-frame-in / one-frame-out cadence) so it does not hear
Reachy's own speaker.

Config: ``REACHY_HARU_URL`` (``wss://`` on the LAN), ``REACHY_HARU_CA_FILE``
(pinned certificate for a private LAN TLS edge). No credentials.
"""

from __future__ import annotations

import asyncio
import collections
import json
import logging
import os
import ssl
import time
from dataclasses import dataclass, field
from inspect import signature
from typing import Any, Callable

import numpy as np
from websockets.asyncio.client import connect as ws_connect
from websockets.exceptions import InvalidStatus

from . import haru_config

log = logging.getLogger("haru_client")

SAMPLE_RATE = 24000
FRAME_SAMPLES = 3200
FRAME_BYTES = FRAME_SAMPLES * 2
MIC_RATE = 16000
CA_FILE_ENV = "REACHY_HARU_CA_FILE"
READY_TIMEOUT_ENV = "REACHY_HARU_READY_TIMEOUT_S"
AUDIBLE_RMS = 100.0
MAX_MESSAGE_BYTES = 131072
_SUPPORTS_PROXY_OPTION = "proxy" in signature(ws_connect).parameters


class _HaruConnect(ws_connect):
    def process_redirect(self, exc):
        # The selected Haru route is the only destination for this call.
        return exc


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name) or default)
    except ValueError:
        return default


def ready_timeout_s() -> float:
    return _env_float(READY_TIMEOUT_ENV, 8.0)


def ssl_context_for(url: str, ca_file: str | None) -> ssl.SSLContext | None:
    """TLS for ``wss://``: verified, optionally against a pinned CA/cert file."""
    if not str(url).lower().startswith("wss://"):
        return None
    if ca_file:
        return ssl.create_default_context(cafile=ca_file)
    return ssl.create_default_context()


def pcm_rms(pcm: bytes) -> float:
    a = np.frombuffer(pcm[: len(pcm) - len(pcm) % 2], dtype="<i2").astype(np.float64)
    return float(np.sqrt(np.mean(a * a))) if a.size else 0.0


@dataclass
class Trace:
    """Timestamped record of one session (ms since the start request)."""

    t0: float = 0.0
    events: list[dict[str, Any]] = field(default_factory=list)
    sent_frames: int = 0
    recv_frames: int = 0
    dropped_send_frames: int = 0
    dropped_recv_frames: int = 0
    first_frame_ms: float | None = None
    first_audible_ms: float | None = None
    send_times: list[float] = field(default_factory=list)
    recv_times: list[float] = field(default_factory=list)
    recv_rms: list[float] = field(default_factory=list)
    sent_rms: list[float] = field(default_factory=list)

    def ms(self) -> float:
        return (time.monotonic() - self.t0) * 1000.0

    def summary(self) -> dict[str, Any]:
        # Frame response: output frame k+1 answers input frame k (frame 0 answers the prompt).
        lat = [self.recv_times[i + 1] - self.send_times[i]
               for i in range(min(len(self.send_times), len(self.recv_times) - 1))]
        p95 = float(np.percentile(lat, 95)) if lat else None
        return {
            "sent_frames": self.sent_frames, "recv_frames": self.recv_frames,
            "dropped_send_frames": self.dropped_send_frames,
            "dropped_recv_frames": self.dropped_recv_frames,
            "first_frame_ms": self.first_frame_ms,
            "first_audible_ms": self.first_audible_ms,
            "frame_response_p50_ms": float(np.percentile(lat, 50)) if lat else None,
            "frame_response_p95_ms": p95,
        }


class HaruClient:
    def __init__(
        self,
        url: str,
        *,
        start_options: dict[str, Any] | None = None,
        ca_file: str | None = None,
        connect_timeout_s: float = 5.0,
        max_send_frames: int = 8,
        max_recv_frames: int = 32,
        connect: Callable[..., Any] | None = None,
    ) -> None:
        self.url = url
        self.start_options = dict(start_options or {})
        self.ca_file = ca_file
        self.connect_timeout_s = connect_timeout_s
        self._connect = connect
        self._mic = bytearray()          # 24 kHz PCM not yet a whole frame
        self._send: collections.deque[bytes] = collections.deque(maxlen=max_send_frames)
        self._recv: collections.deque[tuple[int, bytes]] = collections.deque(maxlen=max_recv_frames)
        self._send_evt: asyncio.Event | None = None
        self._recv_evt: asyncio.Event | None = None
        self._ws: Any = None
        self._tasks: list[asyncio.Task[Any]] = []
        self._ready = False
        self._closed = False
        self._end: dict[str, Any] | None = None
        self._end_evt: asyncio.Event | None = None
        self.last_error: str | None = None
        self.trace = Trace()

    # ---- state ----
    @property
    def ready(self) -> bool:
        return self._ready

    @property
    def ended(self) -> bool:
        return self._end is not None

    def pending_send_frames(self) -> int:
        return len(self._send)

    def drain_pending_for_tests(self) -> list[bytes]:
        out = list(self._send)
        self._send.clear()
        return out

    # ---- mic side (sync, called per 20 ms frame on the pipeline loop) ----
    def feed(self, pcm16k: bytes, *, mute: bool = False) -> None:
        if not pcm16k:
            return
        n_in = len(pcm16k) // 2
        if mute:
            up = b"\x00\x00" * int(round(n_in * SAMPLE_RATE / MIC_RATE))
        else:
            from .live_diarize import resample_pcm16_mono
            up = resample_pcm16_mono(pcm16k, MIC_RATE, SAMPLE_RATE)
        self._mic.extend(up)
        while len(self._mic) >= FRAME_BYTES:
            frame = bytes(self._mic[:FRAME_BYTES])
            del self._mic[:FRAME_BYTES]
            self.feed_frame(frame)

    def feed_frame(self, frame24k: bytes) -> None:
        """Queue one exact 3,200-sample 24 kHz frame (fixture replay uses this)."""
        if len(self._send) == self._send.maxlen:
            self.trace.dropped_send_frames += 1
        self._send.append(frame24k)
        if self._send_evt is not None:
            self._send_evt.set()

    # ---- playback side ----
    async def take_remote_pcm(self, timeout: float = 0.1) -> tuple[int, bytes] | None:
        if self._recv_evt is None:
            if self._recv:
                return self._recv.popleft()
            await asyncio.sleep(timeout)
            return None
        self._recv_evt.clear()
        if self._recv:
            return self._recv.popleft()
        try:
            await asyncio.wait_for(self._recv_evt.wait(), timeout)
        except asyncio.TimeoutError:
            return None
        return self._recv.popleft() if self._recv else None

    def drop_remote_pcm(self) -> None:
        self._recv.clear()

    # ---- lifecycle ----
    async def start(self) -> bool:
        connect = self._connect or _HaruConnect
        self._send_evt = asyncio.Event()
        self._recv_evt = asyncio.Event()
        self._end_evt = asyncio.Event()
        self._closed = False
        self.last_error = None
        self.trace = Trace(t0=time.monotonic())
        kw: dict[str, Any] = {
            "max_size": MAX_MESSAGE_BYTES,
            "compression": None,
            "open_timeout": self.connect_timeout_s,
            "close_timeout": 0.5,
            "ping_interval": None,
        }
        if self._connect is None and _SUPPORTS_PROXY_OPTION:
            kw["proxy"] = None
        ctx = ssl_context_for(self.url, self.ca_file)
        if ctx is not None:
            kw["ssl"] = ctx
        try:
            self._ws = await connect(self.url, **kw)
        except InvalidStatus as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            self.last_error = "busy" if status == 409 else f"http {status}"
            log.warning("haru: connect refused (%s)", self.last_error)
            return False
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"connect failed: {type(exc).__name__}"
            log.warning("haru: %s", self.last_error)
            return False
        try:
            msg = {"type": "start", "sample_rate": SAMPLE_RATE}
            msg.update({k: v for k, v in self.start_options.items()
                        if k not in ("type", "sample_rate")})
            await self._ws.send(json.dumps(msg))
            self.trace.events.append({"t_ms": round(self.trace.ms(), 1), "type": "start_sent"})
            started = await asyncio.wait_for(self._await_started(), self.connect_timeout_s + 30)
        except Exception as exc:  # noqa: BLE001
            self.last_error = self.last_error or f"start failed: {type(exc).__name__}"
            log.warning("haru: %s", self.last_error)
            await self._close_ws()
            return False
        if not started:
            await self._close_ws()
            return False
        self._ready = True
        loop = asyncio.get_running_loop()
        self._tasks = [loop.create_task(self._reader(), name="haru-reader"),
                       loop.create_task(self._sender(), name="haru-sender")]
        return True

    async def _await_started(self) -> bool:
        while True:
            m = await self._ws.recv()
            if isinstance(m, (bytes, bytearray)):
                self._on_audio(bytes(m))
                continue
            ev = self._on_text(m)
            t = ev.get("type")
            if t == "started":
                return True
            if t == "error":
                return False

    def _on_text(self, m: str) -> dict[str, Any]:
        try:
            ev = json.loads(m)
        except ValueError:
            ev = None
        rec = {"t_ms": round(self.trace.ms(), 1)}
        if not isinstance(ev, dict):
            rec["type"] = "unparsed"
        elif ev.get("type") == "error":
            err = ev.get("error")
            code = (err.get("code") or err.get("param")) if isinstance(err, dict) else None
            self.last_error = "busy" if code == "conversation_in_progress" else "provider_error"
            rec.update(type="error", code=self.last_error)
            log.warning("haru: server error (%s)", self.last_error)
        else:
            rec.update(ev)
            if ev.get("type") == "end":
                self._end = ev
                if self._end_evt is not None:
                    self._end_evt.set()
        self.trace.events.append(rec)
        return rec

    def _on_audio(self, pcm: bytes) -> None:
        now = self.trace.ms()
        tr = self.trace
        tr.recv_frames += 1
        tr.recv_times.append(now)
        rms = pcm_rms(pcm)
        tr.recv_rms.append(rms)
        if tr.first_frame_ms is None:
            tr.first_frame_ms = now
        if tr.first_audible_ms is None and rms > AUDIBLE_RMS:
            tr.first_audible_ms = now
        if len(self._recv) == self._recv.maxlen:
            tr.dropped_recv_frames += 1
        self._recv.append((SAMPLE_RATE, pcm))
        if self._recv_evt is not None:
            self._recv_evt.set()

    async def _reader(self) -> None:
        try:
            async for m in self._ws:
                if isinstance(m, (bytes, bytearray)):
                    self._on_audio(bytes(m))
                else:
                    self._on_text(m)
        except Exception as exc:  # noqa: BLE001
            if not self._closed:
                self.last_error = self.last_error or f"disconnected: {type(exc).__name__}"
        finally:
            if not self._closed and self.last_error is None:
                self.last_error = "disconnected"
            self._ready = False
            if self._end_evt is not None:
                self._end_evt.set()
            if self._send_evt is not None:
                self._send_evt.set()

    async def _sender(self) -> None:
        assert self._send_evt is not None
        try:
            while self._ready:
                if not self._send:
                    self._send_evt.clear()
                    await self._send_evt.wait()
                    continue
                frame = self._send.popleft()
                await self._ws.send(frame)
                tr = self.trace
                tr.sent_frames += 1
                tr.send_times.append(tr.ms())
                tr.sent_rms.append(pcm_rms(frame))
        except Exception as exc:  # noqa: BLE001
            if not self._closed:
                self.last_error = self.last_error or f"send failed: {type(exc).__name__}"
            self._ready = False

    async def stop(self, timeout: float = 3.0) -> dict[str, Any] | None:
        """``hang_up`` then wait for ``end``; always closes."""
        was_ready = self._ready
        self._closed = True
        ws = self._ws
        if ws is not None and was_ready:
            try:
                await ws.send(json.dumps({"type": "hang_up"}))
                self.trace.events.append({"t_ms": round(self.trace.ms(), 1), "type": "hang_up_sent"})
                if self._end_evt is not None:
                    await asyncio.wait_for(self._end_evt.wait(), timeout)
            except Exception:  # noqa: BLE001
                pass
        self._ready = False
        await self._close_ws()
        for t in self._tasks:
            if not t.done():
                t.cancel()
        for t in self._tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        self._tasks = []
        self._mic.clear()
        self._send.clear()
        return self._end

    async def abort(self) -> None:
        """Release local I/O immediately when the caller cancels."""
        self._closed = True
        self._ready = False
        if self._ws is not None:
            self._ws.transport.abort()
        await self.stop(timeout=0)

    def request_close(self) -> None:
        self._closed = True

    async def _close_ws(self) -> None:
        ws, self._ws = self._ws, None
        if ws is not None:
            try:
                await ws.close()
            except Exception:  # noqa: BLE001
                pass

    async def reconnect_after_drop(self) -> bool:
        """A fresh session (e.g. after ``max_seconds``); the old one is gone."""
        await self.stop(timeout=0.5)
        self._end = None
        return await self.start()


# ---- module-level adapter used by the local pipeline (mirrors pipecat_client) ----

_client: HaruClient | None = None


def _new_client() -> HaruClient:
    from . import voice_mode as vm
    return HaruClient(
        vm.haru_url() or "",
        start_options={k: v for k, v in haru_config.start_message().items()
                       if k not in ("type", "sample_rate")},
        ca_file=(os.environ.get(CA_FILE_ENV) or "").strip() or None,
    )


def get_client() -> HaruClient:
    global _client
    if _client is None:
        _client = _new_client()
    return _client


def feed(pcm16k: bytes, mute: bool = False) -> None:
    c = _client
    if c is not None and c.ready:
        c.feed(pcm16k, mute=mute)


async def start_for_conversation() -> bool:
    """New session per conversation, with the current card/steering."""
    global _client
    old = _client
    if old is not None:
        await old.stop(timeout=0.5)
    _client = _new_client()
    return await _client.start()


async def stop_for_conversation() -> None:
    c = _client
    if c is not None:
        await c.stop()


async def wait_until_ready(timeout: float | None = None) -> bool:
    c = _client
    if c is None:
        return False
    deadline = time.monotonic() + (ready_timeout_s() if timeout is None else timeout)
    while time.monotonic() < deadline:
        if c.ready:
            return True
        if c.last_error:
            return False
        await asyncio.sleep(0.05)
    return c.ready


def reset_for_tests() -> None:
    global _client
    _client = None
