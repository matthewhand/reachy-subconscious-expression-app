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


def test_listening_chip_lists_spoken_wake_words():
    """When the mic is live, the HUD lists the literal armed phrases."""
    base = BASE.read_text(encoding="utf-8")
    js = JS.read_text(encoding="utf-8")
    glance = GLANCE.read_text(encoding="utf-8")
    assert 'x-text="wakeListeningText()"' in base
    assert "replace(/_/g, ' ')" in base
    assert "listening · " in base
    assert "wakeArmedPhrase()" in js
    assert "wakeListeningButtonLabel()" in js
    assert "wakeArmedPhrase()" in glance
    assert "wakeListeningButtonLabel()" in glance


def test_wake_button_label_is_short_and_list_moves_to_tooltip():
    """Glance wake toggle shows a short state label; armed phrases go to title/aria-label."""
    import re

    js = JS.read_text(encoding="utf-8")
    glance = GLANCE.read_text(encoding="utf-8")
    m = re.search(r"wakeListeningButtonLabel\(\) \{(.*?)\n    \},", js, re.S)
    assert m, "wakeListeningButtonLabel() not found"
    body = m.group(1)
    # Label must not enumerate the armed wake words.
    assert "wakeArmedSpoken" not in body and "join(" not in body
    assert "'Listening'" in body and "'Wake words off'" in body
    # Full list is still exposed via the tooltip / accessible name.
    t = re.search(r"wakeListeningButtonTitle\(\) \{(.*?)\n    \},", js, re.S)
    assert t and "wakeArmedSpoken()" in t.group(1) and "join(', ')" in t.group(1)
    btn = re.search(r'<button[^>]*data-testid="toggle-wakeword".*?</button>', glance, re.S)
    assert btn
    assert ':title="wakeListeningButtonTitle()"' in btn.group(0)
    assert ':aria-label="wakeListeningButtonTitle()"' in btn.group(0)
    assert 'x-text="wakeListeningButtonLabel()"' in btn.group(0)
    assert 'class="hud-icon"' in btn.group(0)
