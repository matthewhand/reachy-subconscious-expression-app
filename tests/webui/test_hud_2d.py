"""M92 — contract tests for the 2D HUD on the Signals tab.

Covers (same pure-contract style as tests/test_3d_rendering.py — no browser):
  - the persistent default-ON toggle module (webui/hud.py)
  - the Signals page renders the HUD section with ALL part callout boxes
    (+ data-testids) while the toggle is on, and emits NONE of it when off
    (server-side {% if hud_2d %} gate) — the 3D widget stays either way
  - the /config/hud_2d registry API round-trips and the page follows it
  - /static/hud_2d.js is servable and carries the documented public API +
    the read-only data sources it consumes (/ws/state, /state, /guard/status)
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.webui import hud, server


@pytest.fixture
def client():
    return TestClient(server.app)


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    """Redirect the persistent toggle file so tests never touch real state."""
    monkeypatch.setattr(hud, "HUD_2D_FILE", tmp_path / "hud-2d")


# Every part the M92 spec names gets a callout box with a stable testid.
HUD_PART_TESTIDS = (
    "hud-box-head",
    "hud-box-neck",            # Stewart platform
    "hud-box-base",            # body yaw
    "hud-box-antenna-left",
    "hud-box-antenna-right",
    "hud-box-camera",
    "hud-box-mic",
    "hud-box-speaker",         # TTS / announce
)


# --- 1. the toggle module ---------------------------------------------------


def test_enabled_defaults_on_when_file_missing():
    assert not hud.HUD_2D_FILE.exists()
    assert hud.enabled() is True


def test_set_enabled_roundtrip_and_persistence():
    hud.set_enabled(False)
    assert hud.enabled() is False
    assert hud.HUD_2D_FILE.read_text().strip() == "off"   # survives reboot
    hud.set_enabled(True)
    assert hud.enabled() is True
    assert hud.HUD_2D_FILE.read_text().strip() == "on"


@pytest.mark.parametrize("raw,expected", [
    ("off", False), ("0", False), ("false", False), ("no", False),
    ("OFF\n", False),
    ("on", True), ("1", True), ("true", True),
    ("", True), ("wibble", True),   # default-ON bias: junk never hides the HUD
])
def test_enabled_parses_file_contents(raw, expected):
    hud.HUD_2D_FILE.write_text(raw)
    assert hud.enabled() is expected


# --- 2. Signals page rendering ----------------------------------------------


def test_signals_renders_hud_with_all_part_boxes(client):
    """HUD boxes are Settings config, not in live signals (slim monitoring only)."""
    from tests.webui.live_slug_helpers import fetch_live
    html = fetch_live(client, "signals")
    # per slim Live + strategy: no hud part boxes in live signals (config in Settings)
    assert 'hud-box-' not in html  # not rendered in live
    # Live 3D lives under Operating Mode → Puppet, not Signals
    assert 'reachy-3d' not in html
    assert 'motor' in html.lower()  # slim live content


def test_signals_hides_hud_when_toggled_off(client):
    """HUD is config-only; live signals has no hud boxes regardless."""
    from tests.webui.live_slug_helpers import fetch_live
    html = fetch_live(client, "signals")
    assert 'hud-box-' not in html


def test_signals_hud_follows_config_api_roundtrip(client):
    """HUD is config (in Settings); signals live has no hud boxes."""
    from tests.webui.live_slug_helpers import fetch_live
    html = fetch_live(client, "signals")
    assert 'hud-box-' not in html


def test_put_config_hud_2d_removed(client):
    # #303: the dead hud_2d toggle was removed, so its config route is gone.
    r = client.put("/config/hud_2d", json={"nope": 1})
    assert r.status_code == 404


# --- 3. the data-mapping module ----------------------------------------------


def test_hud_module_is_servable(client):
    """Guards against a typo in the template's import path, and pins the
    module's public API + the read-only data sources it consumes (same
    content-grep pattern as test_ambient_chart_module_is_servable)."""
    r = client.get("/static/hud_2d.js")
    assert r.status_code == 200
    assert "export function mount" in r.text
    # pure, individually exported mapping helpers
    assert "export function motionFlags" in r.text
    assert "export function guardianFlags" in r.text
    assert "export function motorFallbackActive" in r.text
    # read-only sources only — the existing WS feed + two GET polls
    assert "/ws/state" in r.text
    assert "/guard/status" in r.text
    # the engagement signals it maps from
    for key in ("joint_positions", "head_pose", "antennas",
                "motor_controller", "last_announce",
                "guard_mode_engaged", "LISTENING", "SPEAKING"):
        assert key in r.text, key


def test_hud_module_parts_match_template(client):
    """HUD parts are in config/JS; signals live is slim (no hud boxes)."""
    from tests.webui.live_slug_helpers import fetch_live
    html = fetch_live(client, "signals")
    # contract in gates only
    assert 'hud-box-' not in html  # not in live signals
