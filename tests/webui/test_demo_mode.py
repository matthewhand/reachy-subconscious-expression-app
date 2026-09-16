"""REACHY_DEMO / --demo: mocked guardian + camera, no hardware."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.core import live_contracts
from reachy_subconscious_expression_app.webui import demo, server


@pytest.fixture
def demo_client(monkeypatch, tmp_path):
    monkeypatch.setenv("REACHY_DEMO", "1")
    monkeypatch.setenv("REACHY_AUTH_MODE", "off")
    monkeypatch.setenv("REACHY_GUARDIAN_STATE_FILE", str(tmp_path / "gstate.json"))
    monkeypatch.setenv("REACHY_CAMERA_FRAME_FILE", str(tmp_path / "frame.jpg"))
    demo._installed = False
    orig = live_contracts.write_guardian_request
    demo.install()
    with TestClient(server.app) as client:
        yield client
    live_contracts.write_guardian_request = orig
    demo._installed = False


def test_enabled_reads_env(monkeypatch):
    monkeypatch.delenv("REACHY_DEMO", raising=False)
    assert demo.enabled() is False
    monkeypatch.setenv("REACHY_DEMO", "1")
    assert demo.enabled() is True


def test_install_remaps_ipc_away_from_live_tmp(monkeypatch, tmp_path):
    """REACHY_DEMO=1 without --demo must not write /tmp/reachy-guardian-state.json."""
    monkeypatch.setenv("REACHY_DEMO", "1")
    monkeypatch.setenv("REACHY_DEMO_DIR", str(tmp_path))
    monkeypatch.delenv("REACHY_GUARDIAN_STATE_FILE", raising=False)
    monkeypatch.delenv("REACHY_CAMERA_FRAME_FILE", raising=False)
    demo._installed = False
    orig = live_contracts.write_guardian_request
    demo.install()
    try:
        g = __import__("os").environ.get("REACHY_GUARDIAN_STATE_FILE", "")
        c = __import__("os").environ.get("REACHY_CAMERA_FRAME_FILE", "")
        assert str(tmp_path) in g
        assert "/tmp/reachy-guardian-state.json" not in g
        assert str(tmp_path) in c
        snap = live_contracts.read_guardian_state()
        assert snap is not None
    finally:
        live_contracts.write_guardian_request = orig
        demo._installed = False


def test_demo_banner_on_glance(demo_client):
    r = demo_client.get("/glance")
    assert r.status_code == 200
    assert 'data-testid="demo-banner"' in r.text
    assert "mocked robot" in r.text.lower()
    assert 'data-demo="on"' in r.text


def test_demo_sleep_flips_guardian_snapshot(demo_client):
    r = demo_client.post("/sleep", data={"reason": "pytest"})
    assert r.status_code == 200
    assert r.json().get("ok") is True
    snap = live_contracts.read_guardian_state()
    assert snap is not None
    assert str(snap.get("state")).upper() == "SLEEPING"


def test_demo_guard_and_wake(demo_client):
    assert demo_client.post("/guard/enter").json().get("ok") is True
    snap = live_contracts.read_guardian_state()
    assert snap and snap.get("guard_mode_engaged") is True
    assert demo_client.post("/wake", data={"reason": "pytest"}).json().get("ok") is True
    snap = live_contracts.read_guardian_state()
    assert snap and snap.get("guard_mode_engaged") is False
    assert str(snap.get("state")).upper() in ("IDLE", "LISTENING")


def test_demo_camera_serves_jpeg(demo_client):
    r = demo_client.get("/camera/latest.jpg")
    assert r.status_code == 200
    assert r.headers.get("content-type", "").startswith("image/jpeg")
    assert r.content[:2] == b"\xff\xd8"


def test_cli_exposes_demo_flag():
    text = Path(demo.__file__).with_name("__main__.py").read_text(encoding="utf-8")
    assert "--demo" in text
    assert "REACHY_DEMO" in text
    guide = Path("docs/DEMO.md").read_text(encoding="utf-8")
    assert "mocked robot" in guide
    assert "home interiors" in guide.lower() or "Do not screenshot a live robot camera" in guide
