"""Settings Guard gallery browser + topbar e-stop latch contract tests.

Full gallery grid/browser lives on /settings (not Operating Mode glance).
Topbar motors-at-rest chip is wired via base.html so it renders on every page.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.webui import server


@pytest.fixture
def client():
    return TestClient(server.app)


def test_settings_has_guard_gallery_browser(client):
    html = client.get("/settings").text
    assert 'data-testid="guard-gallery-browser"' in html
    assert 'data-testid="guard-gallery-grid"' in html
    assert 'data-testid="guard-panorama-open"' in html
    assert "guardGalleryBrowser" in html
    assert "/guard/gallery" in html
    assert "/guard/gallery/pin" in html
    assert "/guard/panorama" in html


def test_glance_still_excludes_full_gallery_grid(client):
    html = client.get("/glance?mode=guard").text
    assert 'data-testid="guard-gallery-grid"' not in html
    assert 'data-testid="guard-panorama-open"' not in html
    assert 'data-testid="guard-gallery-browser"' not in html


def test_base_has_estop_latch_chip_wiring(client):
    html = client.get("/glance").text
    assert 'data-testid="topbar-estop-latch"' in html
    assert "motorsAtRestChip" in html
    assert "motors_at_rest" in html


def test_active_hangup_has_hang_busy_outer(client):
    """Active hangup button is disabled while hangBusyOuter() is true."""
    html = client.get("/glance?mode=active").text
    assert 'data-testid="active-hangup"' in html
    assert "hangBusyOuter" in html
    assert ":disabled=\"hangBusyOuter()\"" in html or ":disabled='hangBusyOuter()'" in html
