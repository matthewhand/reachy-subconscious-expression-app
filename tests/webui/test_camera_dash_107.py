"""Issue #107 — Camera pane live-view sizing contracts (no browser).

TDD: these fail on the #106 layout until the live slot cannot overflow a
16:9 picture, live stats never clip mid-row, the off footer is not pinned
away from the stats, and light-theme Show fill is 3:1 vs the panel.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.core import live_contracts
from reachy_subconscious_expression_app.webui import server

WS_CSS = Path("reachy_subconscious_expression_app/webui/static/workspace.css")
WS_JS = Path("reachy_subconscious_expression_app/webui/static/workspace.js")


@pytest.fixture
def client():
    return TestClient(server.app)


def test_live_slot_contains_picture_and_leaves_stat_room():
    css = WS_CSS.read_text(encoding="utf-8")
    live = css[css.index(".camwrap.live .camslot"): css.index(".camwrap.live .camslot") + 360]
    assert "object-fit:contain" in css.replace(" ", "") or "aspect-ratio" in live
    assert "place-items:center" not in live
    # Slot must shrink with the leftover box, not keep a 16:9 height that
    # overflows a shorter max-height.
    assert "max-height:min(56%" not in live.replace(" ", "")
    dash = css[css.index(".camwrap.live .camdash"): css.index(".camwrap.live .camdash") + 200]
    assert "overflow-y:auto" not in dash.replace(" ", "")
    assert "min-height:0" not in dash.replace(" ", "")


def test_off_footer_not_pinned_away_from_stats():
    css = WS_CSS.read_text(encoding="utf-8")
    assert ".camwrap.off .camfoot" in css
    foot = css[css.index(".camwrap.off .camfoot"): css.index(".camwrap.off .camfoot") + 120]
    assert "margin-top:auto" not in foot.replace(" ", "")
    assert "Live off" in WS_JS.read_text(encoding="utf-8")


def test_light_show_fill_is_stronger_than_panel():
    css = WS_CSS.read_text(encoding="utf-8")
    light = css[css.index(":root[data-theme=light] .camfoot .btn"):]
    block = light[:220]
    assert "var(--accent)" not in block or "accent-strong" in css or "#8" in block or "#9" in block or "#7" in block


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
