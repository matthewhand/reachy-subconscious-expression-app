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
    html = _signals_html(client)
    assert 'data-testid="signals-quicknav"' in html
    nav = html.split('data-testid="signals-quicknav"', 1)[1].split("</nav>", 1)[0]
    for target, label in UNGATED_TARGETS:
        assert f'href="#{target}"' in nav, target
        assert f">{label}</a>" in nav, label
    # House chip styling, not bespoke buttons.
    assert 'class="chip"' in nav


def test_every_chip_href_resolves_to_a_real_id(client):
    """No dead anchors: each chip's #target exists as an id on the page."""
    html = _signals_html(client)
    nav = html.split('data-testid="signals-quicknav"', 1)[1].split("</nav>", 1)[0]
    hrefs = re.findall(r'href="#([^"]+)"', nav)
    assert len(hrefs) >= len(UNGATED_TARGETS)
    for target in hrefs:
        assert f'id="{target}"' in html, f"chip #{target} has no target id"


def test_hud_chip_gated_with_hud_section(client):
    """The HUD chip appears iff the HUD section does (same hud_2d toggle),
    so the strip never offers a dead jump."""
    html = _signals_html(client)
    has_section = 'data-testid="hud-2d-section"' in html
    has_chip = 'href="#sec-hud"' in html
    assert has_chip == has_section
    if has_section:
        assert 'id="sec-hud"' in html


def test_quicknav_is_sticky_house_css(client):
    """Sticky within the page via house CSS (.quicknav), with scroll-margin
    on the targets so the strip doesn't cover the heading it jumped to."""
    from pathlib import Path
    css = (Path(server.STATIC) / "style.css").read_text()
    assert ".quicknav" in css
    rule = css.split(".quicknav {", 1)[1].split("}", 1)[0]
    assert "position: sticky" in rule
    assert "var(--bg)" in rule
    assert 'scroll-margin-top' in css


def test_narrow_ambient_subcards_share_2col_grid(client):
    """Noise-class editor + auto-quiet history sit in the established
    responsive 2-col grid (grid-2col-md — collapses on phones)."""
    html = _signals_html(client)
    grid = html.split('class="grid-2col-md"', 1)[1]
    # Both sub-cards open inside the SAME grid wrapper, in order.
    noise_pos = grid.find('id="sec-noise-classes"')
    quiet_pos = grid.find('id="sec-auto-quiet"')
    assert noise_pos != -1 and quiet_pos != -1
    assert noise_pos < quiet_pos
    # The full-width chart stays OUTSIDE (before) the grid.
    chart_pos = html.find('id="ambient-chart"')
    grid_pos = html.find('class="grid-2col-md"')
    assert -1 < chart_pos < grid_pos


def test_existing_sections_and_testids_survive(client):
    """Regression guard: the e2e-pinned headings + testids are untouched."""
    html = _signals_html(client)
    for heading in ("Conversation pipeline", "Ambient noise",
                    "Noise classification", "Auto-quiet history",
                    "Motor controller", "Recent desires", "Mood",
                    "Last announce", "State + transitions"):
        assert heading in html, heading
    for tid in ("listening-badge", "realtime-api-badge", "motion-state",
                "expression-model-badge", "noise-class-table",
                "save-thresholds-btn"):
        assert f'data-testid="{tid}"' in html, tid
    assert 'id="reachy-3d"' in html
    assert 'id="ambient-chart"' in html
    assert 'class="signals-grid"' in html
