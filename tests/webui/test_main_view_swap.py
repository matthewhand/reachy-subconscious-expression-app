"""Swap webcam and 3D avatar between the kiosk main stage and the right pip."""

from pathlib import Path

HTML = Path("reachy_subconscious_expression_app/webui/templates/glance.html")
BASE = Path("reachy_subconscious_expression_app/webui/templates/base.html")
CSS = Path("reachy_subconscious_expression_app/webui/static/style.css")
JS = Path("reachy_subconscious_expression_app/webui/static/overlay_drag.js")
R3D = Path("reachy_subconscious_expression_app/webui/static/robot_3d.js")


def test_swap_slots_and_buttons_exist():
    html = HTML.read_text(encoding="utf-8")
    assert 'data-view-slot="main"' in html
    assert 'data-view-slot="side"' in html
    assert 'data-testid="view-slot-side"' in html
    assert 'data-testid="glance-camera"' in html
    assert 'data-testid="swap-main-view"' in html
    assert 'data-testid="swap-side-view"' in html
    assert html.count("data-swap-main-view") >= 2
    assert 'id="reachy-3d-hud"' in html
    assert 'id="reachy-stage-poster"' in html
    # Surfaces start in their default slots; JS moves them on swap.
    side = html[html.find('data-view-slot="side"'): html.find("mode-card__pose")]
    main = html[html.find('data-view-slot="main"'): html.find("pane-toggle-puppet")]
    assert 'id="reachy-3d-hud"' in side
    assert 'data-testid="glance-camera"' in main
    assert 'id="reachy-stage-poster"' in main


def test_swap_persists_and_moves_surfaces():
    base = BASE.read_text(encoding="utf-8")
    js = JS.read_text(encoding="utf-8")
    r3d = R3D.read_text(encoding="utf-8")
    assert "reachy-main-view" in base
    assert 'data-main-view' in base
    assert "window.reachyMainView" in js
    assert "toggleMainView" in js
    assert "placeMainView" in js
    assert "MAIN_VIEW_STORE" in js
    assert "appendChild(avatar)" in js
    assert "appendChild(camera)" in js
    assert "data-main-view" in r3d


def test_swap_css_fills_whichever_slot_holds_the_surface():
    css = CSS.read_text(encoding="utf-8")
    assert ".view-slot--main" in css
    assert ".view-slot--side" in css
    assert ".view-swap--main" in css
    assert ".glance-camera" in css
    assert 'html[data-camera-stream="off"] .glance-stage__poster' in css
    assert '.glance-camera-status[hidden]' in css
    assert ".glance-stage::after" not in css
    assert ".view-slot--main #reachy-3d-hud" in css
    assert ".mode-shell--stage:not([data-mode=\"puppet\"]) .view-slot--main #reachy-3d-hud" in css
    assert ".view-slot--side .glance-camera" in css
    assert 'html[data-ui-density="simple"][data-stage="kiosk"] .view-swap' in css
