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
    r = client.get("/overview")
    assert r.status_code == 200
    html = r.text
    assert 'data-testid="quick-controls"' in html
    # Mode toggles + the on-boot mode dropdown
    for tid in (
        "qc-listening-toggle", "qc-guard-toggle", "qc-patrol-toggle",
        "qc-antenna-toggle", "qc-autosleep-toggle", "qc-bootmode",
        "qc-bootchime-toggle",
    ):
        assert f'data-testid="{tid}"' in html, tid
    # On-boot dropdown offers all four modes (incl. the fully-off 'disabled')
    for opt in ("disabled", "sleep", "awake", "guard"):
        assert f'value="{opt}"' in html, opt
    # Lifecycle
    assert 'data-testid="qc-sleep-btn"' in html
    assert 'data-testid="qc-wake-btn"' in html
    # Motors
    assert 'data-testid="qc-reset-head-btn"' in html
    assert 'data-testid="qc-stand-straight-btn"' in html


def test_quick_controls_wire_to_existing_endpoints():
    """The toggles must POST to the real contracts, not invent new paths."""
    html = client.get("/overview").text
    for endpoint in (
        "/listening", "/boot_chime", "/guard/enter", "/guard/exit",
        "/guard/patrol", "/antenna", "/autosleep", "/boot_mode", "/sleep", "/wake",
        "/control/terminate_motors", "/control/reset_head",
        "/control/stand_up_straight",
    ):
        assert f"'{endpoint}'" in html, endpoint


def test_estop_is_destructive_and_confirmed():
    """E-STOP keeps the red styling + a confirm step (never one-click)."""
    html = client.get("/overview").text
    assert 'data-testid="qc-estop-btn"' in html
    assert 'data-testid="qc-estop-confirm"' in html
    assert "btn--danger" in html
    # the button opens the confirm modal rather than firing immediately
    assert "estopConfirm = true" in html


def test_listening_toggle_present_and_points_to_wake_words():
    """Listening is now a real master toggle (not a status note); it still
    points at the Wake Words tab for picking which words respond."""
    html = client.get("/overview").text
    assert 'data-testid="qc-listening-toggle"' in html
    assert "'/listening'" in html
    assert 'href="/wake_words"' in html
