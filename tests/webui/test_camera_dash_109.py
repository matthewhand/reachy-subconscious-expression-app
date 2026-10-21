"""Issue #109 — Camera tile live width, off shrink, details (no browser).

TDD: these fail on the #108 layout until a short live tile can show a
≥240px-wide 16:9 picture, an off pane hugs its content, and compact live
rows keep roll / uniformity / clear / motion / pose / Δ / thresholds /
share / speed / recentre / Slack pending behind a title or tap-to-expand.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.core import live_contracts
from reachy_subconscious_expression_app.webui import server

WS_CSS = Path("reachy_subconscious_expression_app/webui/static/workspace.css")
WS_JS = Path("reachy_subconscious_expression_app/webui/static/workspace.js")

_LIVE_DETAIL_WORDS = (
    "roll", "unif", "clear", "pose", "share", "pending",
    "th ", "spd", "rec",
)


@pytest.fixture
def client():
    return TestClient(server.app)


def _live_camdash_js() -> str:
    js = WS_JS.read_text(encoding="utf-8")
    start = js.index("function camDash()")
    return js[start:start + 2800]


def test_live_camera_tile_grows_for_usable_picture():
    css = WS_CSS.read_text(encoding="utf-8")
    assert ":has(.camwrap.live)" in css
    block = css[css.index(":has(.camwrap.live)"):]
    # 16:9 contain needs ≥135px slot height for a 240px-wide picture.
    assert "min-height:250px" in block[:400].replace(" ", "")
    live_slot = css[css.index(".grp.col > div:has(> .pane[data-p=cam] .camwrap.live)"):]
    live_slot = live_slot[:160].replace(" ", "")
    assert "min-height:250px" in live_slot
    assert "250px!important" not in live_slot


def test_off_camera_pane_shrinks_to_content():
    css = WS_CSS.read_text(encoding="utf-8")
    assert ":has(.camwrap.off)" in css
    off = css[css.index(":has(.camwrap.off)"): css.index(":has(.camwrap.off)") + 360]
    compact = off.replace(" ", "")
    assert "flex:01auto" in compact or "flex:0 1 auto" in off
    assert ".camwrap.off" in css
    wrap = css[css.index(".camwrap.off{"): css.index(".camwrap.off{") + 200]
    assert "position:relative" in wrap.replace(" ", "")
    assert "overflow:visible" in wrap.replace(" ", "")


def test_live_compact_keeps_full_details_reachable():
    js = _live_camdash_js()
    assert "camDashOpen" in js or "cam:dash" in WS_JS.read_text(encoding="utf-8")
    assert "data-do=\"cam:dash\"" in js or "cam:dash" in WS_JS.read_text(encoding="utf-8")
    assert "title=" in js or "title='" in js
    live = js[js.index("if(D.camOn)"):]
    for word in _LIVE_DETAIL_WORDS:
        assert word in live, word


def test_rest_and_camera_dash_still_untouched(client, monkeypatch):
    written: list[tuple[str, str | None]] = []
    monkeypatch.setattr(
        live_contracts, "write_guardian_request",
        lambda verb, arg=None: written.append((verb, arg)) or True)
    r = client.post("/statue_rest")
    assert r.status_code == 200 and r.json()["action"] == "statue_rest"
    assert written == [(live_contracts.VERB_STATUE_REST, None)]
    dash = client.get("/debug/camera_dash")
    assert dash.status_code == 200
    body = dash.json()
    assert set(body) >= {"mode", "peek", "wave", "tracking", "slack"}


def test_latest_capture_204_and_live_off_kept():
    js = WS_JS.read_text(encoding="utf-8")
    assert "Live off" in js and "Show" in js and "Stop" in js
    r = TestClient(server.app).get("/guard/latest_capture")
    assert r.status_code == 204
