"""Quick controls — wake/sleep live on Operating Mode; e-stop is global chrome.

Overview is no longer a tab (persistent strip above the nav). These tests pin
that global chrome + Operating Mode still cover the former overview actions.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.webui import server

client = TestClient(server.app)


def test_overview_strip_and_modes_cover_quick_actions():
    """Global strip + Operating Mode home replace the old Overview quick panel."""
    home = client.get("/glance").text
    assert 'data-testid="overview-strip"' in home
    assert 'data-testid="topbar-settings"' in home
    # The duplicate cube button (topbar-r3d-hud) was removed; the puppet
    # overlay button is the single toggle for the 3D + puppet pane.
    assert 'data-testid="topbar-r3d-hud"' not in home
    assert 'data-testid="topbar-camera-stream"' in home
    assert 'data-testid="topbar-overlay-modes"' in home
    assert 'data-testid="sleep-wakeup-toggle"' not in home
    assert 'data-testid="topbar-overlay-puppet"' in home
    assert 'data-testid="mode-sleep"' in home
    assert 'data-testid="mode-wake"' in home


def test_estop_is_destructive_global():
    """E-stop lives in base topbar on every page."""
    html = client.get("/glance").text
    assert "terminate_motors" in html
    assert 'data-testid="topbar-terminate-motors"' in html


def test_listening_points_to_settings_area():
    """Listening complexity stays in Settings / Wake words."""
    html = client.get("/settings").text
    assert 'data-testid="topbar-settings"' in html
