"""Guardian's opt-in GPT-Live bridge transport and caller VAD framing."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import stat
from pathlib import Path
from dataclasses import dataclass
from urllib.parse import urlsplit

from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException


MIC_RATE = 16000
MIC_BYTES = 640
RATE = 24000
FRAME_SAMPLES = 3200
FRAME_BYTES = FRAME_SAMPLES * 2
DETECTOR = "caller_vad_v1"
BACKEND = "gpt-live-1.1"
BRIDGE_PATH = "/v1/reachy/gpt-live"


@dataclass(frozen=True)
class BridgeEnd:
    reason: str
    finalization_confirmed: bool


def _validate(url: str, token: str) -> None:
    endpoint = urlsplit(url)
    if (
        endpoint.scheme != "ws"
        or endpoint.hostname != "127.0.0.1"
        or endpoint.port is None
        or endpoint.netloc != f"127.0.0.1:{endpoint.port}"
        or endpoint.path != BRIDGE_PATH
        or endpoint.query
        or endpoint.fragment
        or not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token)
    ):
        raise ValueError("invalid private GPT-Live bridge configuration")


def configured_bridge() -> tuple[str, str] | None:
    url = os.environ.get("REACHY_GPT_LIVE_BRIDGE_URL", "").strip()
    token = os.environ.get("REACHY_GPT_LIVE_BRIDGE_TOKEN", "").strip()
    try:
        _validate(url, token)
    except ValueError:
        return None
    return url, token


class _LoopbackConnect(connect):
    def process_redirect(self, exc):
        # Keep both the TCP destination and the bridge credential on loopback.
        return exc


def _put_latest(queue: asyncio.Queue, item) -> None:
    if queue.full():
        queue.get_nowait()
    queue.put_nowait(item)


class GPTLiveClient:
    """One private call. Guardian supplies 20 ms post-AEC PCM and its WebRTC VAD."""

    def __init__(self, url: str, token: str, detect_speech, *, tunnel_socket=None) -> None:
        _validate(url, token)
        self._tunnel_socket = tunnel_socket
        self._url = url
        self._token = token
        self._detect_speech = detect_speech
        self._mic = bytearray()
        self._speech = bytearray()
        self._input = asyncio.Queue(maxsize=4)
        self._output = asyncio.Queue(maxsize=16)
        self._sending = asyncio.Lock()
        self._finished = asyncio.Event()
        self._opening_attempted = False
        self._hanging_up = False
        self._ws = None
        self._tasks = []
        self.end: BridgeEnd | None = None

    @property
    def ready(self) -> bool:
        return self._ws is not None and bool(self._tasks) and not self._finished.is_set()

    @property
    def pending_playback(self) -> bool:
        return not self._output.empty()

    async def start(self) -> bool:
        if self._opening_attempted:
            return False
        self._opening_attempted = True
        try:
            async with asyncio.timeout(12):
                transport = {}
                if self._tunnel_socket:
                    path = Path(self._tunnel_socket)
                    parent = path.parent.stat()
                    endpoint = path.lstat()
                    if (not path.is_absolute() or parent.st_uid != os.getuid() or parent.st_mode & 0o077
                            or endpoint.st_uid != os.getuid() or not stat.S_ISSOCK(endpoint.st_mode)):
                        raise ValueError("private tunnel socket required")
                    transport = {"unix": True, "path": str(path)}
                self._ws = await _LoopbackConnect(
                    self._url,
                    additional_headers={"Authorization": "Bearer " + self._token},
                    proxy=None, open_timeout=4, close_timeout=.4, max_size=131072,
                    compression=None, ping_interval=None, **transport,
                )
                await self._ws.send(json.dumps({
                    "type": "start", "sample_rate": RATE, "speech_detector": DETECTOR,
                }))
                event = json.loads(await self._ws.recv())
                if (
                    event.get("type") != "started"
                    or event.get("backend") != BACKEND
                    or event.get("speech_detector") != DETECTOR
                    or event.get("sample_rate") != RATE
                    or event.get("frame_samples") != FRAME_SAMPLES
                ):
                    raise ValueError("invalid bridge handshake")
        except asyncio.CancelledError:
            await self.stop()
            raise
        except (TimeoutError, OSError, AttributeError, ValueError, WebSocketException):
            self.end = BridgeEnd("startup_failed", False)
            self._finished.set()
            await self.stop()
            return False

        self._tasks = [
            asyncio.create_task(self._send_audio(), name="gpt-live-send"),
            asyncio.create_task(self._read_bridge(), name="gpt-live-read"),
        ]
        return True

    def feed(self, pcm16k: bytes, *, mute: bool = False) -> bool:
        if not self.ready or self._hanging_up:
            return False
        if len(pcm16k) != MIC_BYTES:
            raise ValueError("expected 20 ms of 16 kHz mono PCM16")
        from .live_diarize import resample_pcm16_mono

        try:
            voiced = not mute and any(pcm16k) and bool(self._detect_speech(pcm16k, MIC_RATE))
        except Exception as exc:
            raise ValueError("caller speech detector failed") from exc
        up = bytes(960) if mute else resample_pcm16_mono(pcm16k, MIC_RATE, RATE)
        self._mic.extend(up)
        self._speech.extend(bytes([voiced]) * (len(up) // 2))
        while len(self._mic) >= FRAME_BYTES:
            flag = int(any(self._speech[:FRAME_SAMPLES]))
            _put_latest(self._input, bytes([flag]) + self._mic[:FRAME_BYTES])
            del self._mic[:FRAME_BYTES]
            del self._speech[:FRAME_SAMPLES]
        return voiced

    async def take_remote_pcm(self, timeout: float = .1) -> tuple[int, bytes] | None:
        with contextlib.suppress(TimeoutError):
            return await asyncio.wait_for(self._output.get(), timeout)

    async def _send_audio(self) -> None:
        try:
            while not self._finished.is_set():
                frame = await self._input.get()
                async with self._sending:
                    if not self._hanging_up and not self._finished.is_set():
                        async with asyncio.timeout(.5):
                            await self._ws.send(frame)
        except (TimeoutError, OSError, WebSocketException):
            await self._ws.close()

    async def _read_bridge(self) -> None:
        try:
            async for message in self._ws:
                if isinstance(message, bytes):
                    if len(message) % 2:
                        break
                    _put_latest(self._output, (RATE, message))
                    continue
                event = json.loads(message)
                if event.get("type") == "end":
                    reason = event.get("reason")
                    self.end = BridgeEnd(
                        reason if isinstance(reason, str) else "transport_closed",
                        event.get("finalization_confirmed") is True,
                    )
                    break
        except (OSError, AttributeError, ValueError, WebSocketException):
            pass
        finally:
            if self.end is None:
                self.end = BridgeEnd("transport_closed", False)
            if not self.end.finalization_confirmed:
                while not self._output.empty():
                    self._output.get_nowait()
            self._finished.set()

    async def abort(self) -> None:
        """Disconnect a local Stop while letting the bridge finalize its provider."""
        self._finished.set()
        if self._ws is not None:
            self._ws.transport.abort()
        await self.stop()

    async def stop(self) -> BridgeEnd | None:
        ws = self._ws
        if ws is None:
            return self.end
        try:
            if self.ready and not self._hanging_up:
                self._hanging_up = True
                with contextlib.suppress(TimeoutError, OSError, WebSocketException):
                    async with asyncio.timeout(2.6):
                        async with self._sending:
                            if not self._finished.is_set():
                                await ws.send('{"type":"hang_up"}')
                        await self._finished.wait()
        finally:
            try:
                await ws.close()
            finally:
                for task in self._tasks:
                    task.cancel()
                await asyncio.gather(*self._tasks, return_exceptions=True)
                self._tasks.clear()
                self._ws = None
                self._mic.clear()
                self._speech.clear()
                self._finished.set()
        return self.end
