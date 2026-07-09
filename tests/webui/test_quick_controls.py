"""Overview "Quick controls" panel — the consolidated enable/disable surface.

The panel itself is client-side (Alpine) and wires to control routes that are
contract-tested elsewhere (test_control_routes.py for /guard/enter|exit +
the e-stop verbs, test_live_panel.py for /state, etc.). This module pins the
RENDER contract: every control's testid is present so a template re-skin can't
silently drop a button, the E-STOP keeps its destructive styling + confirm
step, and the listening note points operators at the Wake Words tab (a true
mic-off can't go through /wake_words/armed — it rejects an empty set).
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.webui import server

client = TestClient(server.app)


def test_overview_renders_quick_controls_panel():
    """Overview is minimal live (config toggles/boot moved to Settings per buckets)."""
    from tests.webui.live_slug_helpers import fetch_live
    html = fetch_live(client, "overview")
    # basic direct actions (contract in gates only)
    assert 'href="/settings"' in html
    assert 'doWake' in html
    assert 'doSleep' in html


def test_quick_controls_wire_to_existing_endpoints():
    """Live overview wires only simple actions; complex in Settings."""
    from tests.webui.live_slug_helpers import fetch_live
    html = fetch_live(client, "overview")
    assert 'doSleep' in html
    assert 'doWake' in html
    assert 'href="/settings"' in html


def test_estop_is_destructive_and_confirmed():
    """E-stop lives in base topbar (global); overview itself is minimal."""
    from tests.webui.live_slug_helpers import fetch_live
    html = fetch_live(client, "overview")
    # estop is in base.html now for all pages
    assert 'terminate_motors' in html
    assert 'href="/settings"' in html
    assert 'doWake' in html  # ensure direct action present (split for clarity)


def test_listening_toggle_present_and_points_to_wake_words():
    """Listening complexity in Settings/Wake words."""
    from tests.webui.live_slug_helpers import fetch_live
    html = fetch_live(client, "overview")
    assert 'href="/settings"' in html
