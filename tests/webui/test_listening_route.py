"""Contract tests for the /listening (wake-word mic master switch) route.

GET reports the current state (default ON); POST flips it (FAMILY tier). The
persistent file is redirected to ``tmp_path``.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.behaviours import listening
from reachy_subconscious_expression_app.webui import server

BASE = Path("reachy_subconscious_expression_app/webui/templates/base.html")
GLANCE = Path("reachy_subconscious_expression_app/webui/templates/glance.html")
JS = Path("reachy_subconscious_expression_app/webui/static/glance_mode.js")


@pytest.fixture
def client():
    return TestClient(server.app)


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(listening, "LISTENING_FILE", tmp_path / "listening")


def test_get_default_on(client):
    r = client.get("/listening")
    assert r.status_code == 200
    assert r.json() == {"enabled": True}


def test_post_disable_then_get(client):
    r = client.post("/listening", json={"enabled": False})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert client.get("/listening").json() == {"enabled": False}


def test_post_reenable(client):
    client.post("/listening", json={"enabled": False})
    client.post("/listening", json={"enabled": True})
    assert client.get("/listening").json() == {"enabled": True}


def test_listening_chip_is_short_label():
    """HUD chip says 'listening' only — the word list overflowed the topbar."""
    base = BASE.read_text(encoding="utf-8")
    js = JS.read_text(encoding="utf-8")
    glance = GLANCE.read_text(encoding="utf-8")
    assert 'x-text="wakeListeningText()"' in base
    assert "return 'listening';" in base
    text_fn = base.split("wakeListeningText()")[1].split("wakeListeningTitle()")[0]
    assert "words.join(', ')" not in text_fn
    assert "return 'listening';" in text_fn
    assert "wakeArmedPhrase()" in js
    assert "wakeListeningButtonLabel()" in js
    assert ">Wake<" in glance or "\n          Wake\n" in glance
    assert "tap Active" not in glance
    assert "until Active" not in glance
    assert "tap Statue" in glance
    assert "wakeArmedPhrase()" not in glance.split("simple-primary-sleep")[1][:500]


def test_phone_topbar_keeps_reachy_wordmark():
    """Phone HUD must not clip the product name to 'Reac'."""
    css = Path("reachy_subconscious_expression_app/webui/static/style.css").read_text(
        encoding="utf-8"
    )
    assert "html[data-viewport=\"phone\"] .brand__product { flex-shrink: 0; }" in css
    assert "html[data-viewport=\"phone\"] .hud-island--id" in css
    assert 'overflow: hidden' not in css.split('html[data-viewport="phone"] .hud-island--id')[1][:180]
    assert "html[data-viewport=\"phone\"] .hud-bar .btn-estop .estop-label-short" in css
    short = css.split('html[data-viewport="phone"] .hud-bar .btn-estop .estop-label-short')[1][:120]
    assert "display: inline" in short


def test_wake_status_badges_are_short():
    """Status column used to clip 'broken — cannot listen' / 'stop-word (always on)'."""
    html = Path("reachy_subconscious_expression_app/webui/templates/wake_words.html").read_text(
        encoding="utf-8"
    )
    css = Path("reachy_subconscious_expression_app/webui/static/style.css").read_text(
        encoding="utf-8"
    )
    assert "state_badge('error', 'err'" in html
    assert "state_badge('active', 'stop'" in html
    assert "state_badge('error', 'broken — cannot listen'" not in html
    assert "state_badge('active', 'stop-word (always on)'" not in html
    assert "table.wake-words { display: table; min-width: 860px; }" in css or "min-width: 960px; display: table" in css
    assert "min-width: 7rem;" in css.split("table.wake-words td:last-child")[1][:240]


def test_pad_view_defaults_to_a_real_mode():
    """Active must highlight Statue or Animated — not a leftover 'glance' padView."""
    js = JS.read_text(encoding="utf-8")
    assert "start === 'sleep' ? 'sleep' : 'statue'" in js
    assert "padView: (start === 'guard' ? 'guard' : (start === 'puppet' ? 'puppet' : 'glance'))" not in js
