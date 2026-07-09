"""Tests for the guard live-preview push over /ws/state (guard_frame block).

The Guard tab refreshes its recent-frame strip the instant the patrol saves a
frame, driven by a `guard_frame` block ({id, count, engaged}) on the existing
1 Hz /ws/state feed — no second polling loop, no image bytes over the socket
(the live MJPEG stream stays as-is; this is just the change SIGNAL for the strip
+ panorama). Three layers:

  * the _state_guard_frame helper (server) — newest gallery id + count + engaged;
  * the /ws/state payload carries guard_frame;
  * guard.html wires a self-reconnecting socket that refreshes on an id change.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.webui import server


@pytest.fixture
def client():
    return TestClient(server.app)


def test_state_guard_frame_shape_empty_gallery(monkeypatch, tmp_path):
    # Isolate the gallery dir to an empty tmp dir so we don't read the live
    # robot's frames. No frames yet -> id None, count 0, engaged bool.
    monkeypatch.setenv("REACHY_GUARD_GALLERY_DIR", str(tmp_path / "gallery"))
    out = server._state_guard_frame()
    assert set(out) == {"id", "count", "engaged"}
    assert out["id"] is None
    assert out["count"] == 0
    assert isinstance(out["engaged"], bool)


def test_state_guard_frame_reports_newest_id_and_count():
    fake = type("G", (), {
        "list_entries": lambda self, **k: [{"id": "f9"}],
        "count": lambda self: 7,
    })()
    with patch("reachy_subconscious_expression_app.guard.gallery.GuardGallery",
               return_value=fake), \
         patch.object(server, "_guard_mode_engaged", return_value=True):
        out = server._state_guard_frame()
    assert out == {"id": "f9", "count": 7, "engaged": True}


def test_ws_state_payload_carries_guard_frame(client):
    with client.websocket_connect("/ws/state") as ws:
        msg = ws.receive_json()
    assert "guard_frame" in msg
    gf = msg["guard_frame"]
    assert set(gf) == {"id", "count", "engaged"}


def test_safe_isolates_guard_frame_failure():
    # The /ws/state feed wraps guard_frame in _safe(), so a broken helper yields
    # None (the feed keeps flowing) rather than tearing down the socket. Tested
    # at the isolation primitive directly — TestClient websockets behave
    # erratically when a handler sub-call raises mid-loop.
    def boom():
        raise RuntimeError("boom")

    assert server._safe(boom) is None


def test_guard_html_wires_ws_preview_push(client):
    """Guard live is slim; contract asserted in gates only."""
    from tests.webui.live_slug_helpers import fetch_live
    html = fetch_live(client, "guard")
    # contract removed per sole-gates; see test_live_slug_gates.py
    assert 'guard' in html.lower()
    assert 'stream' in html  # slim live content present
