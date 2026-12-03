import json

import httpx
import pytest

from reachy_subconscious_expression_app.conversation import pipeline_catalog as catalog, voice_mode


class Stream(httpx.AsyncByteStream):
    def __init__(self, payload):
        self.payload = payload

    async def __aiter__(self):
        yield self.payload


def response(status, data):
    return httpx.Response(status, stream=Stream(json.dumps(data).encode()))


BASE = "http://127.0.0.1:9876"
READY = {"status": "ready", "transports": ["webrtc"]}
PROFILES = [
    {"id": "previous", "stt": "asr-old", "llm": "chat-old", "tts": "speech-old"},
    {"id": "current", "stt": "asr", "llm": "chat", "tts": "speech"},
]
CATALOG = {"version": 1, "active": "current", "pipelines": PROFILES}


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "data", "selected"), [
    (200, CATALOG, "current"),
    (404, {"detail": "Not Found"}, None),
    (200, None, "fail"),
    (503, {}, "fail"),
    (302, {}, "fail"),
])
async def test_discovery_uses_only_the_configured_runner(status, data, selected):
    seen = []

    def handle(request):
        seen.append((request.method, str(request.url)))
        return (response(200, READY) if request.url.path == "/status" else response(status, data))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle), trust_env=False) as client:
        if selected == "fail":
            with pytest.raises(ValueError):
                await catalog.discover(client, BASE)
        else:
            found = await catalog.discover(client, BASE)
            if selected:
                assert found.active == selected
                assert [p.id for p in found.pipelines] == ["previous", "current"]
            else:
                assert found is None
    assert seen == [("GET", BASE + "/status"), ("GET", BASE + "/v1/voice/pipelines")]


@pytest.mark.asyncio
async def test_discovery_checks_transport_before_catalog():
    def handle(request):
        assert request.url.path == "/status"
        return response(200, {"status": "ready", "transports": ["websocket"]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(ValueError, match="WebRTC"):
            await catalog.discover(client, BASE)


@pytest.mark.parametrize("data", [
    {**CATALOG, "version": True},
    {**CATALOG, "active": "absent"},
    {**CATALOG, "pipelines": PROFILES + [PROFILES[0]]},
    {**CATALOG, "pipelines": [{**PROFILES[0], "tts": "https://elsewhere.invalid"}]},
])
def test_catalog_rejects_invalid_descriptions(data):
    with pytest.raises(ValueError):
        catalog.parse_catalog(data)


def test_auto_overrides_stale_wake_mode_without_bypassing_scope(monkeypatch):
    from reachy_subconscious_expression_app.core import user_settings

    voice_mode.clear_session_override()
    user_settings.set_value("voice_mode", "auto")
    monkeypatch.setenv("REACHY_WAKEWORD_VOICE_MODES", "okay_nabu:haru")
    monkeypatch.setenv("REACHY_PIPECAT_ENABLED", "1")
    monkeypatch.setenv("REACHY_PIPECAT_URL", "http://127.0.0.1:9876")
    monkeypatch.setenv("REACHY_PIPECAT_FALLBACK", "local")
    monkeypatch.setenv("REACHY_PIPECAT_LAN_ONLY", "1")
    user_settings.set_value("processing_scope", "lan")
    assert voice_mode.resolve_session(wake_id="okay_nabu").path == "pipecat"

    monkeypatch.setenv("REACHY_PIPECAT_LAN_ONLY", "0")
    monkeypatch.setenv("REACHY_PIPECAT_ALLOW_CLOUD", "0")
    blocked = voice_mode.resolve_session(wake_id="okay_nabu")
    assert blocked.path == "pipecat_unavailable"
    assert blocked.fail_closed

    user_settings.set_value("voice_mode", "local")
    assert voice_mode.current(wake_id="okay_nabu") == "haru"


def test_auto_discards_raw_rtvi_errors():
    from reachy_subconscious_expression_app.conversation.pipecat_client import PipecatClient

    client = PipecatClient()
    client.auto_pipeline = True
    for fatal, code in [(False, "pipeline_error"), (True, "pipeline_stopped")]:
        client._on_dc_message(json.dumps({
            "label": "rtvi-ai", "type": "error",
            "data": {"error": "private provider error", "fatal": fatal},
        }))
        assert client.failure == code


@pytest.mark.asyncio
async def test_discovery_refuses_oversized_catalog():
    def handle(request):
        if request.url.path == "/status":
            return response(200, READY)
        return httpx.Response(200, stream=Stream(b" " * 16385))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(ValueError, match="limit"):
            await catalog.discover(client, BASE)
