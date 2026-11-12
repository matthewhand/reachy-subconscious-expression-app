"""Issue #66 — Glance phone layout + toggle styling, and #67 GET gating.

Pixel checks need a real browser (done by hand with headless Playwright; see
the issue). These tests pin the source-level contract so it cannot regress
silently: the toggles are not styled like selected modes, the phone layout
rules exist, and the compact default pane is not the Puppet pane.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.webui import server

WEBUI = Path(server.__file__).parent
GLANCE = (WEBUI / "templates" / "glance.html").read_text()
BASE = (WEBUI / "templates" / "base.html").read_text()
CSS = (WEBUI / "static" / "style.css").read_text()
MODE_JS = (WEBUI / "static" / "glance_mode.js").read_text()


def _button(testid: str) -> str:
    m = re.search(r'<button[^>]*data-testid="%s"[^>]*>' % re.escape(testid), GLANCE)
    assert m, testid
    return m.group(0)


@pytest.mark.parametrize("testid", ["toggle-chat-gate", "toggle-webcam"])
def test_feature_toggles_do_not_look_like_selected_modes(testid):
    tag = _button(testid)
    assert "btn--toggle" in tag
    assert "aria-pressed" in tag
    # the selected-mode highlight is btn--primary; a toggle must never use it
    assert "btn--primary" not in tag


def test_toggle_shows_explicit_on_off_text():
    assert GLANCE.count('class="tog-state"') >= 2


def test_phone_header_stacks_with_matching_specificity():
    rules = re.findall(r"@media \(max-width: 900px\)\s*\{([\s\S]+?\})", CSS)
    assert any("html[data-ui-density] header.hud-bar" in rule
               and "grid-template-columns: minmax(0, 1fr)" in rule
               for rule in rules)


def test_phone_kiosk_uses_full_width_swipe_panes():
    phone = CSS.split("/* Phone kiosk: scroll one full-width pane at a time. */", 1)[1]
    assert 'grid-template-areas: "camera modes sensors"' in phone
    assert "grid-template-columns: repeat(3, 100%)" in phone
    assert "scroll-snap-type: x mandatory" in phone


def test_compact_default_pane_is_not_puppet():
    m = re.search(r"defaultFocus\(\)[\s\S]{0,900}?return \"none\";", BASE)
    assert m, "compact default focus must be none (not puppet)"


def test_sleep_mode_dismisses_the_puppet_pane():
    assert "m === 'sleep'" in MODE_JS
    seg = MODE_JS[MODE_JS.index("m === 'sleep'"):][:500]
    assert "ov.set('puppet', false" in seg


# ---- #67: presence-revealing GETs need the family token -------------------

LAN = ("192.0.2.5", 12345)
TOKEN = "fam-token-67"


@pytest.mark.parametrize("path", ["/ambient_noise/history", "/camera/stream"])
def test_activity_reads_are_family_tier(monkeypatch, path):
    monkeypatch.setenv("REACHY_AUTH_MODE", "enforce")
    monkeypatch.setenv("REACHY_TOKEN", TOKEN)
    c = TestClient(server.app, client=LAN)
    assert c.get(path).status_code == 401
    assert c.get(path, headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 200
