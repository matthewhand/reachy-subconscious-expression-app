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
