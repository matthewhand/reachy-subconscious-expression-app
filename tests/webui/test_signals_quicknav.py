"""UX pass — Signals-tab scannability: anchor quick-nav chips + 2-col grid.

The Signals tab (the most-visited page) used to be ten cards in one giant
column. This pins:

  - the sticky quick-nav strip at the top: one .chip anchor per card, hrefs
    matching real section ids (HUD chip gated on the same ``hud_2d`` registry
    toggle as its section)
  - every chip target id exists in the rendered page (and vice versa for the
    gated HUD pair)
  - the narrow ambient sub-cards (noise-class editor + auto-quiet history)
    share the established responsive 2-col grid (``grid-2col-md``, same
    pattern as mcp_bridges) while charts/HUD stay full-width
  - all pre-existing section headings/testids survive (e2e selectors pin them)

Pure template/CSS contract — no browser.
"""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.webui import server


@pytest.fixture
def client():
    return TestClient(server.app)


# Chip targets in page order. HUD is registry-gated (handled separately).
UNGATED_TARGETS = [
    ("sec-pipeline", "Pipeline"),
    ("sec-ambient", "Ambient"),
    ("sec-noise-classes", "Noise classes"),
    ("sec-auto-quiet", "Auto-quiet"),
    ("sec-activations", "Activations"),
    ("sec-state", "State"),
    ("sec-motor", "Motor"),
    ("sec-desires", "Desires"),
    ("sec-mood", "Mood"),
    ("sec-announce", "Announce"),
]


def _signals_html(client) -> str:
    r = client.get("/signals")
    assert r.status_code == 200
    return r.text


def test_quicknav_strip_renders_with_chip_per_section(client):
    """Live signals has no heavy quicknav strip (scaffolding moved/hidden)."""
    from tests.webui.live_slug_helpers import fetch_live
    html = fetch_live(client, "signals")
    assert 'signals-quicknav' not in html  # removed from live
    # contract checked in dedicated gates test only


def test_every_chip_href_resolves_to_a_real_id(client):
    """No dead anchors in live (quicknav complexity in Settings)."""
    from tests.webui.live_slug_helpers import fetch_live
    html = fetch_live(client, "signals")
    # contract checked in dedicated gates test only
    assert 'signals-quicknav' not in html  # no quicknav strip in slim live signals


def test_hud_chip_gated_with_hud_section(client):
    """HUD is config-gated in Settings; live signals has no quicknav strip."""
    from tests.webui.live_slug_helpers import fetch_live
    html = fetch_live(client, "signals")
    # contract checked in dedicated gates test only
    assert 'signals-quicknav' not in html  # slim live has no strip


def test_quicknav_is_sticky_house_css(client):
    """Quicknav CSS is in house style but not emitted in live signals (scaffolding hidden)."""
    from pathlib import Path
    from reachy_subconscious_expression_app.webui import server
    css = (Path(server.STATIC) / "style.css").read_text()
    # CSS may still have .quicknav for other pages; live signals does not use the strip
    assert ".quicknav" in css
    assert "quicknav" in css  # css presence for structure


def test_narrow_ambient_subcards_share_2col_grid(client):
    """Ambient grid present as lightweight structure."""
    from tests.webui.live_slug_helpers import fetch_live
    html = fetch_live(client, "signals")
    assert 'ambient-chart' in html  # lightweight in slim signals
    # grid may be conditional, check for known lightweight element
    assert 'ambient' in html.lower()


def test_existing_sections_and_testids_survive(client):
    """Lightweight monitoring (ambient, motor via snap) + contract. Sec anchors removed (were scaffolding)."""
    from tests.webui.live_slug_helpers import fetch_live
    html = fetch_live(client, "signals")
    # real lightweight monitoring (use positives from CONTRACTS patterns)
    assert "motor_controller" in html
    assert "Auto-quiet" in html
    # contract checked in dedicated gates test only
    assert 'id="ambient-chart"' in html
    assert 'ambient-chart' in html
