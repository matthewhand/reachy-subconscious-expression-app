"""Issue #105 — Camera pane leftovers + glance 404 contracts (no browser).

TDD: these fail on the #104 layout until live video has a usable min height,
short panes show a compact live-off status, tall panes don't leave a hole
under the footer, Show has a distinct fill, and /glance stops 404-spamming
missing STL meshes and an empty /guard/latest_capture.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.core import live_contracts
from reachy_subconscious_expression_app.webui import server

WS_JS = Path("reachy_subconscious_expression_app/webui/static/workspace.js")
WS_CSS = Path("reachy_subconscious_expression_app/webui/static/workspace.css")
R3D_JS = Path("reachy_subconscious_expression_app/webui/static/robot_3d.js")
GLANCE_JS = Path("reachy_subconscious_expression_app/webui/static/glance_mode.js")
THUMB_JS = Path("reachy_subconscious_expression_app/webui/static/topbar_thumb.js")
GALLERY = Path("reachy_subconscious_expression_app/webui/routers/guard_gallery.py")


@pytest.fixture
def client():
    return TestClient(server.app)


def test_live_slot_has_usable_min_height():
    css = WS_CSS.read_text(encoding="utf-8")
    assert ".camwrap.live .camslot" in css
    live = css[css.index(".camwrap.live .camslot"): css.index(".camwrap.live .camslot") + 280]
    assert "min-height:0" in live.replace(" ", "")
    assert "object-fit:contain" in css.replace(" ", "")


def test_short_pane_keeps_compact_live_off_status():
    js = WS_JS.read_text(encoding="utf-8")
    css = WS_CSS.read_text(encoding="utf-8")
    assert "cam-live-st" in js
    assert "Live off" in js
    assert "data-testid=\"cam-live-st\"" in js
    assert "cam-live-st" in css
    cam = css[css.index("/* ---- camera"):]
    short = cam[cam.index("@container body (max-height:260px)"):]
    assert "cam-live-st" in short[:900]
    assert ".camfoot{display:none}" in short[:900].replace(" ", "")


def test_off_slot_collapses_and_footer_uses_remaining_space():
    css = WS_CSS.read_text(encoding="utf-8")
    assert ".camwrap.off .camslot" in css
    off = css[css.index(".camwrap.off .camslot"): css.index(".camwrap.off .camslot") + 120]
    assert "display:none" in off.replace(" ", "")
    assert ".camwrap.off .camfoot" in css
    foot = css[css.index(".camwrap.off .camfoot"): css.index(".camwrap.off .camfoot") + 80]
    assert "margin-top:auto" not in foot.replace(" ", "")


def test_show_button_uses_distinct_accent_fill():
    css = WS_CSS.read_text(encoding="utf-8")
    assert ".camfoot .btn" in css
    block = css
    # The live-view control must not blend into --panel.
    assert "background:var(--accent)" in block
    assert "color:var(--accent-ink)" in block
    assert ".camhud .cam-live-btn{display:none;height:26px;font-size:11.5px;margin-left:auto;background:var(--panel)" not in css


def test_debug_camera_dash_schema_still_has_required_keys(client):
    r = client.get("/debug/camera_dash")
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) >= {"mode", "peek", "wave", "tracking", "slack"}
    assert body["mode"]["label"]
    blob = str(body).lower()
    assert "jpeg" not in blob and "base64" not in blob
    assert "/home/" not in blob and "xoxb" not in blob


def test_rest_route_still_untouched(client, monkeypatch):
    written: list[tuple[str, str | None]] = []
    monkeypatch.setattr(
        live_contracts, "write_guardian_request",
        lambda verb, arg=None: written.append((verb, arg)) or True)
    r = client.post("/statue_rest")
    assert r.status_code == 200 and r.json()["action"] == "statue_rest"
    assert written == [(live_contracts.VERB_STATUE_REST, None)]


def test_latest_capture_empty_is_204_not_404(client):
    r = client.get("/guard/latest_capture")
    assert r.status_code == 204
    assert (r.content or b"") in (b"", b"null")
    r = client.get("/guard/latest_capture?prefer_detection=1")
    assert r.status_code == 204


def test_mesh_index_is_200_and_lists_presence(client):
    r = client.get("/robot-3d/mesh-index")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body.get("ok") is True
    assert "available" in body
    assert isinstance(body.get("files"), list)
    assert "jpeg" not in str(body).lower()


def test_robot_3d_skips_stl_fetches_when_meshes_absent():
    js = R3D_JS.read_text(encoding="utf-8")
    assert "/robot-3d/mesh-index" in js
    assert "loadMeshCb" in js
    assert "BoxGeometry" in js
    assert "placeholder" in js.lower()


def test_glance_and_thumb_treat_204_as_no_capture():
    glance = GLANCE_JS.read_text(encoding="utf-8")
    thumb = THUMB_JS.read_text(encoding="utf-8")
    r3d = R3D_JS.read_text(encoding="utf-8")
    gallery = GALLERY.read_text(encoding="utf-8")
    assert "status === 204" in glance or "status==204" in glance.replace(" ", "")
    assert "status === 204" in thumb or "status==204" in thumb.replace(" ", "")
    assert "status === 204" in r3d or "status==204" in r3d.replace(" ", "")
    assert "status_code=204" in gallery or "status_code = 204" in gallery
