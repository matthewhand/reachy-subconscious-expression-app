"""Read the active pipeline advertised by the configured Pipecat runner."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import re
from urllib.parse import urlsplit

import httpx

_MAX_BYTES = 16384
_MISSING = object()
_ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}")


@dataclass(frozen=True)
class VoicePipeline:
    id: str
    stt: str
    llm: str
    tts: str


@dataclass(frozen=True)
class PipelineCatalog:
    active: str
    pipelines: tuple[VoicePipeline, ...]


def parse_catalog(data: object) -> PipelineCatalog:
    if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
        raise ValueError("Unsupported Pipecat pipeline catalog")
    items, active = data.get("pipelines"), data.get("active")
    if not isinstance(items, list) or not 1 <= len(items) <= 16 or not isinstance(active, str):
        raise ValueError("Invalid Pipecat pipeline catalog")
    pipelines = []
    for item in items:
        values = [item.get(key) for key in ("id", "stt", "llm", "tts")] if isinstance(item, dict) else []
        if not values or not all(isinstance(v, str) and _ALIAS.fullmatch(v) and "://" not in v for v in values):
            raise ValueError("Invalid Pipecat pipeline entry")
        pipelines.append(VoicePipeline(*values))
    ids = {p.id for p in pipelines}
    if len(ids) != len(pipelines) or active not in ids:
        raise ValueError("Invalid active Pipecat pipeline")
    return PipelineCatalog(active, tuple(pipelines))


async def _read_json(http: httpx.AsyncClient, url: str, *, allow_missing: bool = False):
    async with http.stream("GET", url, headers={"Accept-Encoding": "identity"}) as response:
        if response.status_code == 404 and allow_missing:
            return _MISSING
        if response.status_code != 200 or response.headers.get("content-encoding", "identity") != "identity":
            raise ValueError("Pipecat discovery request did not return JSON")
        body = bytearray()
        async for chunk in response.aiter_raw():
            if len(body) + len(chunk) > _MAX_BYTES:
                raise ValueError("Pipecat discovery response exceeded its limit")
            body.extend(chunk)
    return json.loads(body)


async def discover(http: httpx.AsyncClient, base: str) -> PipelineCatalog | None:
    """Require WebRTC on the configured runner. None means legacy WebRTC."""
    target = urlsplit(base)
    if (target.scheme not in ("http", "https") or not target.hostname
            or target.username is not None or target.query or target.fragment):
        raise ValueError("Pipecat discovery requires a configured HTTP(S) URL")
    async with asyncio.timeout(3):
        status = await _read_json(http, base.rstrip("/") + "/status")
        transports = status.get("transports") if isinstance(status, dict) else None
        if not isinstance(transports, list) or "webrtc" not in transports or status.get("status") != "ready":
            raise ValueError("Pipecat did not advertise WebRTC")
        catalog = await _read_json(http, base.rstrip("/") + "/v1/voice/pipelines", allow_missing=True)
    return None if catalog is _MISSING else parse_catalog(catalog)
