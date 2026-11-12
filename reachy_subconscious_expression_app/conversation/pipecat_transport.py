"""Pluggable Pipecat transport seam.

The LAN runner is ``-t webrtc`` only. ``smallwebrtc`` is the default and
the only implemented Pipecat-runner transport. ``websocket_protobuf`` is
a reserved name (the NeMo sidecar already uses that codec); constructing
it for the Pipecat runner raises — the live service returns 400.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

TRANSPORT_SMALLWEBRTC = "smallwebrtc"
TRANSPORT_WEBSOCKET = "websocket_protobuf"
DEFAULT_TRANSPORT = TRANSPORT_SMALLWEBRTC


class TransportUnavailable(RuntimeError):
    """Requested transport cannot talk to the configured runner."""


def normalize(name: str | None) -> str:
    raw = (name or "").strip().lower()
    if raw in ("webrtc", "small-webrtc", "small_webrtc", TRANSPORT_SMALLWEBRTC):
        return TRANSPORT_SMALLWEBRTC
    if raw in (TRANSPORT_WEBSOCKET, "websocket", "protobuf"):
        return TRANSPORT_WEBSOCKET
    return DEFAULT_TRANSPORT


@dataclass
class SmallWebRTCTransport:
    """HTTP signaling + aiortc peer connection (see ``pipecat_client``)."""

    base_url: str
    name: str = TRANSPORT_SMALLWEBRTC


def make_transport(name: str | None, *, base_url: str, **_kw: Any) -> SmallWebRTCTransport:
    kind = normalize(name)
    if kind == TRANSPORT_WEBSOCKET:
        raise TransportUnavailable(
            "Pipecat runner is configured for webrtc only; "
            "websocket_protobuf is not a Pipecat-runner transport"
        )
    return SmallWebRTCTransport(base_url=base_url.rstrip("/"))
