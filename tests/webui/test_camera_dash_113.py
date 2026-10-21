"""Issue #113 — Camera follow-ups after #110 (no browser).

TDD: fail on the #110 layout until the More popover cards do not stretch,
the popover stays inside the pane, phone-off hugs `.phone-pane`, the 768
Custom slot shrinks with the hugged pane, and Inspector keeps a 143px floor
so MOTORS stays fully visible beside a 250px live Camera tile.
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


def test_more_popover_cards_do_not_stretch():
    css = WS_CSS.read_text(encoding="utf-8")
    assert ".cd-pop .cd-sec" in css
    pop = css[css.index(".cd-pop .cd-sec"): css.index(".cd-pop .cd-sec") + 80]
    compact = pop.replace(" ", "")
    assert "flex:00auto" in compact or "flex:0 0 auto" in pop
    block = css[css.index(".cd-pop{"): css.index(".cd-pop{") + 420]
    compact = block.replace(" ", "")
    assert "overflow-y:auto" in compact or "max-height" in compact


def test_phone_off_pane_hugs_like_desktop():
    css = WS_CSS.read_text(encoding="utf-8")
    assert ".phone-pane:has(.camwrap.off)" in css
    phone = css[css.index(".phone-pane:has(.camwrap.off)"):]
    chunk = phone[:280].replace(" ", "")
    assert "flex:01auto" in chunk or "flex:0 1 auto" in phone[:280]
    assert ".phone-pane:has(.camwrap.off) .pb" in css
    pb = css[css.index(".phone-pane:has(.camwrap.off) .pb"):]
    assert "container:body/inline-size" in pb[:160].replace(" ", "")


def test_tablet_off_slot_shrinks_with_hugged_pane():
    css = WS_CSS.read_text(encoding="utf-8")
    assert ".ws > div:has(> .pane[data-p=cam] .camwrap.off)" in css
    slot = css[css.index(".ws > div:has(> .pane[data-p=cam] .camwrap.off)"):]
    assert "flex:0 1 auto" in slot[:120].replace(" ", "") or "flex:01auto" in slot[:120].replace(" ", "")


def test_inspector_keeps_motors_floor_beside_live_camera():
    css = WS_CSS.read_text(encoding="utf-8")
    assert "min-height:143px" in css.replace(" ", "")
    assert ":has(> .pane[data-p=state])" in css
    js = WS_JS.read_text(encoding="utf-8")
    assert "min-height:250px" in css.replace(" ", "")
    start = js.index("function placeCamPop")
    end = js.index("function paintCam", start)
    chunk = js[start:end]
    assert "querySelectorAll" in chunk
    assert ".cd-pop" in chunk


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
    assert set(dash.json()) >= {"mode", "peek", "wave", "tracking", "slack"}


def test_live_off_and_more_less_kept():
    js = WS_JS.read_text(encoding="utf-8")
    assert "Live off" in js and "More" in js and "Less" in js
    assert "aria-expanded" in js
    assert "camDashOpen=false" in js.replace(" ", "") or "camDashOpen:false" in js.replace(" ", "")
