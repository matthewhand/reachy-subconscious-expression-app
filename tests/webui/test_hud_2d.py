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
    r = client.get("/signals")
    assert r.status_code == 200
    assert 'data-testid="hud-2d-section"' in r.text
    for tid in HUD_PART_TESTIDS:
        assert f'data-testid="{tid}"' in r.text, tid
    # the data-mapping module the page mounts
    assert "/static/hud_2d.js" in r.text
    # hand-authored SVG, theme-consistent (CSS variables, not hardcoded hex)
    assert "<svg" in r.text
    assert "var(--accent)" in r.text and "var(--border)" in r.text
    # light-up class the JS toggles + the fade-out transition
    assert "hud-on" in r.text
    assert "transition" in r.text


def test_signals_hides_hud_when_toggled_off(client):
    hud.set_enabled(False)
    r = client.get("/signals")
    assert r.status_code == 200
    assert 'data-testid="hud-2d-section"' not in r.text
    for tid in HUD_PART_TESTIDS:
        assert f'data-testid="{tid}"' not in r.text, tid
    assert "/static/hud_2d.js" not in r.text
    # the 3D widget stays regardless of the HUD toggle
    assert 'id="reachy-3d"' in r.text


def test_signals_hud_follows_config_api_roundtrip(client):
    # default ON
    b = client.get("/config/hud_2d").json()
    assert b["ok"] is True and b["value"] == {"enabled": True}
    # turn off via the unified /config API → page stops emitting the HUD
    r = client.put("/config/hud_2d", json={"enabled": False})
    assert r.status_code == 200
    assert r.json()["value"] == {"enabled": False}
    assert 'data-testid="hud-2d-section"' not in client.get("/signals").text
    # back on → markup returns
    client.put("/config/hud_2d", json={"enabled": True})
    assert 'data-testid="hud-2d-section"' in client.get("/signals").text


def test_put_config_hud_2d_rejects_bad_body(client):
    r = client.put("/config/hud_2d", json={"nope": 1})
    assert r.status_code == 400
    assert r.json()["ok"] is False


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
    """The JS PARTS list and the template's data-part attributes must agree —
    a rename on either side would silently leave a box dark."""
    js = client.get("/static/hud_2d.js").text
    page = client.get("/signals").text
    for part in ("head", "neck", "base", "antenna-left", "antenna-right",
                 "camera", "mic", "speaker"):
        assert f"'{part}'" in js, part
        assert f'data-part="{part}"' in page, part
