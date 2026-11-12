"""Live NeMo diarize — fake WS client-ready order, disconnect/backoff, sleep."""

from __future__ import annotations

import asyncio
import json

import pytest

from reachy_subconscious_expression_app.conversation import live_diarize as ld
from reachy_subconscious_expression_app.conversation import pipecat_codec


class _FakeWS:
    def __init__(self, incoming=None, *, close_after: int | None = None):
        self.sent: list[bytes] = []
        self._incoming = list(incoming or [])
        self._close_after = close_after
        self.closed = False

    async def send(self, data):
        self.sent.append(data if isinstance(data, (bytes, bytearray)) else bytes(data))
        if self._close_after is not None and len(self.sent) >= self._close_after:
            raise ConnectionError("peer closed")

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._incoming:
            return self._incoming.pop(0)
        await asyncio.sleep(60)
        raise StopAsyncIteration

    async def close(self):
        self.closed = True


@pytest.fixture
def isolate(monkeypatch):
    ld.reset_for_tests()
    monkeypatch.delenv(ld.DISCOVERY_ENV, raising=False)
    yield
    ld.reset_for_tests()
    monkeypatch.delenv(ld.DISCOVERY_ENV, raising=False)


def test_unset_env_is_off_no_behaviour(isolate, monkeypatch):
    monkeypatch.delenv(ld.DISCOVERY_ENV, raising=False)
    assert ld.diarize_enabled() is False
    assert ld.enabled() is False
    assert ld.discovery_url() is None
    ld.feed(b"\x00" * 640)
    assert ld.latest_final() is None
    labeled, meta = ld.label_user_turn("hello")
    assert labeled == "hello"
    assert meta["used"] is False


def test_diarize_enabled_reads_env_flag(isolate, monkeypatch):
    monkeypatch.delenv(ld.DISCOVERY_ENV, raising=False)
    assert ld.diarize_enabled() is False
    monkeypatch.setenv(ld.DISCOVERY_ENV, "http://diarize-host.example:7861/connect")
    assert ld.diarize_enabled() is True
    monkeypatch.delenv(ld.DISCOVERY_ENV, raising=False)
    assert ld.diarize_enabled() is False


@pytest.mark.asyncio
async def test_client_ready_before_audio(isolate):
    ws = _FakeWS()
    connected = asyncio.Event()

    async def discover(_url: str) -> str:
        return "ws://diarize-host.example:8766"

    async def connect(_url: str):
        connected.set()
        return ws

    client = ld.LiveDiarizeClient(discovery="http://diarize-host.example:7861/connect",
                                  discover_fn=discover, connect_fn=connect)
    await client.ensure_running()
    await asyncio.wait_for(connected.wait(), timeout=1.0)
    for _ in range(50):
        if client.ready:
            break
        await asyncio.sleep(0.01)
    assert client.ready
    assert ws.sent, "client-ready must be the first frame"
    first = pipecat_codec.decode_frame(bytes(ws.sent[0]))
    assert first["kind"] == "message"
    assert first["data"]["type"] == "client-ready"
    assert first["data"]["label"] == "rtvi-ai"
    assert first["data"]["data"]["version"] == "1.1.0"
    assert "about" in first["data"]["data"]

    client.feed(b"\x11\x00" * 320)
    for _ in range(50):
        if len(ws.sent) >= 2:
            break
        await asyncio.sleep(0.01)
    assert len(ws.sent) >= 2
    audio = pipecat_codec.decode_frame(bytes(ws.sent[1]))
    assert audio["kind"] == "audio"
    assert len(audio["audio"]) == 640
    assert audio["sample_rate"] == 16000
    assert audio["num_channels"] == 1
    await client.close()


@pytest.mark.asyncio
async def test_disconnect_uses_exponential_backoff(isolate):
    sleeps: list[float] = []
    connects = 0

    async def discover(_url: str) -> str:
        return "ws://diarize-host.example:8766"

    async def connect(_url: str):
        nonlocal connects
        connects += 1
        return _FakeWS(close_after=1)

    async def fake_sleep(delay: float):
        sleeps.append(float(delay))
        if len(sleeps) >= 3:
            raise asyncio.CancelledError

    client = ld.LiveDiarizeClient(
        discovery="http://diarize-host.example:7861/connect",
        discover_fn=discover,
        connect_fn=connect,
        sleep_fn=fake_sleep,
    )
    await client.ensure_running()
    try:
        await asyncio.wait_for(client._task, timeout=1.0)
    except (asyncio.CancelledError, asyncio.TimeoutError):
        pass
    assert connects >= 2
    assert sleeps
    assert sleeps[0] >= ld.BACKOFF_INITIAL_S
    if len(sleeps) >= 2:
        assert sleeps[1] >= sleeps[0]
        assert sleeps[1] <= ld.BACKOFF_CAP_S
    # No tight loop: first wait is at least 250 ms.
    assert min(sleeps) >= 0.25
    client.request_close()


@pytest.mark.asyncio
async def test_failed_discovery_does_not_raise(isolate):
    async def discover(_url: str) -> str | None:
        raise ConnectionError("no service")

    sleeps: list[float] = []

    async def fake_sleep(delay: float):
        sleeps.append(delay)
        raise asyncio.CancelledError

    client = ld.LiveDiarizeClient(
        discovery="http://diarize-host.example:7861/connect",
        discover_fn=discover,
        sleep_fn=fake_sleep,
    )
    await client.ensure_running()
    try:
        await asyncio.wait_for(client._task, timeout=1.0)
    except (asyncio.CancelledError, asyncio.TimeoutError):
        pass
    assert client.state in ("discovery_failed", "closed")
    assert sleeps
    client.request_close()


@pytest.mark.asyncio
async def test_no_streaming_while_asleep(isolate):
    ws = _FakeWS()

    async def discover(_url: str) -> str:
        return "ws://diarize-host.example:8766"

    async def connect(_url: str):
        return ws

    client = ld.LiveDiarizeClient(
        discovery="http://diarize-host.example:7861/connect",
        discover_fn=discover,
        connect_fn=connect,
    )
    await client.ensure_running()
    for _ in range(50):
        if client.ready:
            break
        await asyncio.sleep(0.01)
    assert client.ready
    n_ready = len(ws.sent)
    client.deny()
    client.request_close()
    client.feed(b"\x22\x00" * 320)
    await asyncio.sleep(0.05)
    assert len(ws.sent) == n_ready
    await client.close()


def test_module_feed_noop_when_asleep(isolate, monkeypatch):
    monkeypatch.setenv(ld.DISCOVERY_ENV, "http://diarize-host.example:7861/connect")
    client = ld.get_client()
    client.allow()
    client._ready = True
    sent: list[bytes] = []

    class _Q:
        def put_nowait(self, chunk):
            sent.append(chunk)

    client._audio = _Q()  # type: ignore[assignment]
    client.feed(b"\x00" * 640)
    assert sent
    sent.clear()
    ld.close_from_guardian()
    ld.feed(b"\x00" * 640)
    assert sent == []


@pytest.mark.asyncio
async def test_incoming_final_transcription(isolate):
    env = {
        "label": "rtvi-ai",
        "type": "user-transcription",
        "data": {
            "text": "<speaker_1> I checked the numbers.",
            "final": True,
            "timestamp": "t1",
        },
    }
    frame = pipecat_codec.encode_message_frame(env)
    ws = _FakeWS(incoming=[frame])

    async def discover(_url: str) -> str:
        return "ws://diarize-host.example:8766"

    async def connect(_url: str):
        return ws

    client = ld.LiveDiarizeClient(
        discovery="http://diarize-host.example:7861/connect",
        discover_fn=discover,
        connect_fn=connect,
    )
    await client.ensure_running()
    for _ in range(50):
        if client.latest_final() is not None:
            break
        await asyncio.sleep(0.01)
    utt = client.latest_final()
    assert utt is not None
    assert utt.speaker_id == 1
    assert utt.text == "I checked the numbers."
    assert utt.final is True
    await client.close()


def test_client_ready_payload_shape():
    msg = ld.client_ready_message("uid-1")
    assert msg["label"] == "rtvi-ai"
    assert msg["type"] == "client-ready"
    assert msg["id"] == "uid-1"
    assert msg["data"]["version"] == "1.1.0"
    assert isinstance(msg["data"]["about"], dict)
    blob = json.dumps(msg)
    assert "10.0." not in blob
    assert "192.168." not in blob
