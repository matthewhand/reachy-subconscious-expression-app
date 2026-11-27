"""Sunday morning quiet override via existing WebUI API."""
import pytest
from fastapi.testclient import TestClient
from reachy_subconscious_expression_app.audio import night_volume as nv
from reachy_subconscious_expression_app.webui import server
from pathlib import Path


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(nv, "STATE_FILE", tmp_path / "night-volume.json")
    for name in (nv.ENV_ENABLED, nv.ENV_START, nv.ENV_END, nv.ENV_PCT, nv.ENV_QUIET_NOTIF):
        monkeypatch.delenv(name, raising=False)


def test_sunday_override_can_be_saved_read_and_cleared_without_volume_change():
    client = TestClient(server.app)
    nv.set_config(enabled=True, start="20:00", end="08:00", volume_pct=1)
    r = client.post("/night_volume", json={"sunday_end":"09:00"})
    assert r.status_code == 200 and r.json()["sunday_end"] == "09:00"
    got = client.get("/night_volume").json()
    assert got["start"]=="20:00" and got["end"]=="08:00" and got["sunday_end"]=="09:00"
    assert got["volume_pct"]==1
    assert client.post("/night_volume", json={"sunday_end":"20:00"}).status_code == 400
    assert client.post("/night_volume", json={"sunday_end":"07:00"}).status_code == 400
    assert client.get("/night_volume").json()["sunday_end"] == "09:00"
    assert client.post("/night_volume", json={"sunday_end":""}).status_code == 200
    assert "sunday_end" not in client.get("/night_volume").json()


def test_schedule_ui_exposes_sunday_override_control():
    html=Path("reachy_subconscious_expression_app/webui/templates/_schedule_editor.html").read_text()
    js=Path("reachy_subconscious_expression_app/webui/static/schedule.js").read_text()
    assert 'id="rh-sunday-end"' in html
    assert "body.sunday_end" in js
    assert "j.sunday_end" in js
    assert "rh-sunday-end" in js
