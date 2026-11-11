"""Live NeMo diarize obeys processing_scope (device off, lan needs a LAN URL)."""

from __future__ import annotations

import asyncio

import pytest

from reachy_subconscious_expression_app.conversation import live_diarize as ld
from reachy_subconscious_expression_app.core import processing_scope as ps
from reachy_subconscious_expression_app.core import user_settings as us

LAN_URL = "http://diarize-host.lan:7861/connect"
PUBLIC_URL = "https://diarize.example.com/connect"


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "user-settings.json"))
    us._cache["key"] = None
    us._cache["data"] = {}
    ld.reset_for_tests()
    yield
    ld.reset_for_tests()
    us._cache["key"] = None
    us._cache["data"] = {}


@pytest.mark.parametrize("scope,url,ok", [
    ("cloud", LAN_URL, True),
    ("cloud", PUBLIC_URL, True),
    ("lan", LAN_URL, True),
    ("lan", PUBLIC_URL, False),
    ("device", LAN_URL, False),
])
def test_diarize_enabled_follows_scope(monkeypatch, scope, url, ok):
    monkeypatch.setenv(ld.DISCOVERY_ENV, url)
    ps.set_scope(scope)
    assert ld.diarize_enabled() is ok
    assert ld.enabled() is ok


def test_unset_url_stays_off_in_every_scope(monkeypatch):
    monkeypatch.delenv(ld.DISCOVERY_ENV, raising=False)
    for scope in ps.SCOPES:
        ps.set_scope(scope)
        assert ld.diarize_enabled() is False


def test_device_scope_feeds_nothing_and_never_labels(monkeypatch):
    monkeypatch.setenv(ld.DISCOVERY_ENV, LAN_URL)
    client = ld.get_client()
    client.allow()
    client._audio = asyncio.Queue(maxsize=ld.AUDIO_QUEUE_MAX)
    client.handle_rtvi({"label": "rtvi-ai", "type": "user-transcription",
                        "data": {"text": "<speaker_1> hi", "final": True}})
    ps.set_scope("device")
    ld.feed(b"\x00" * ld.CHUNK_BYTES)
    assert client._audio.qsize() == 0
    text, meta = ld.label_user_turn("hello")
    assert text == "hello" and meta["used"] is False
    ps.set_scope("cloud")
    ld.feed(b"\x00" * ld.CHUNK_BYTES)
    assert client._audio.qsize() == 1
    text, meta = ld.label_user_turn("hello")
    assert text == "Speaker 1: hello" and meta["used"] is True


def test_device_scope_start_never_connects(monkeypatch):
    monkeypatch.setenv(ld.DISCOVERY_ENV, LAN_URL)
    ps.set_scope("device")
    calls: list[str] = []

    async def discover(url):
        calls.append(url)
        return None

    ld._CLIENT = ld.LiveDiarizeClient(discover_fn=discover)

    async def run():
        await ld.start_for_conversation()
        await asyncio.sleep(0.05)
        await ld.stop_for_conversation()

    asyncio.run(run())
    assert calls == []


def test_finals_are_bounded():
    client = ld.LiveDiarizeClient()
    for i in range(ld.FINALS_MAX + 20):
        client.handle_rtvi({"label": "rtvi-ai", "type": "user-transcription",
                            "data": {"text": f"<speaker_{i % 3}> t{i}", "final": True}})
    finals = client.final_turns()
    assert len(finals) == ld.FINALS_MAX
    assert finals[-1].text == f"t{ld.FINALS_MAX + 19}"


def test_module_feed_does_not_read_settings_per_frame(monkeypatch):
    """Per-frame tee consults diarize_enabled at most every 0.5 s."""
    from reachy_subconscious_expression_app.conversation import live_diarize as ldm

    seen = []
    monkeypatch.setattr(ldm, "diarize_enabled", lambda: seen.append(1) or False)
    ldm._FEED_GATE.reset()
    for _ in range(25):
        ldm.feed(b"\x00\x00" * 320)
    assert len(seen) == 1
