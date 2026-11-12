"""Pipecat transport seam is WebRTC-first; websocket is reserved only."""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.conversation import pipecat_transport as pt


def test_default_and_known_names():
    assert pt.DEFAULT_TRANSPORT == pt.TRANSPORT_SMALLWEBRTC
    assert pt.normalize(None) == pt.TRANSPORT_SMALLWEBRTC
    assert pt.normalize("smallwebrtc") == pt.TRANSPORT_SMALLWEBRTC
    assert pt.normalize("webrtc") == pt.TRANSPORT_SMALLWEBRTC
    assert pt.normalize("websocket_protobuf") == pt.TRANSPORT_WEBSOCKET
    assert pt.normalize("nope") == pt.TRANSPORT_SMALLWEBRTC


def test_make_transport_rejects_websocket_for_pipecat_runner():
    with pytest.raises(pt.TransportUnavailable) as exc:
        pt.make_transport(pt.TRANSPORT_WEBSOCKET, base_url="http://pipecat-host.lan:8186")
    assert "webrtc" in str(exc.value).lower()


def test_smallwebrtc_transport_is_constructible():
    t = pt.make_transport(pt.TRANSPORT_SMALLWEBRTC, base_url="http://pipecat-host.lan:8186")
    assert t.name == pt.TRANSPORT_SMALLWEBRTC
    assert t.base_url.endswith(":8186")
