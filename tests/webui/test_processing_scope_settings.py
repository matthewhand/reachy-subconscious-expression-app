"""Settings API + /state expose processing_scope (default lan)."""

from __future__ import annotations

from fastapi.testclient import TestClient

import pytest

from reachy_subconscious_expression_app.core import processing_scope as ps
from reachy_subconscious_expression_app.webui import server
from reachy_subconscious_expression_app.webui import settings_registry as reg


@pytest.fixture(autouse=True)
def _isolate_scope(tmp_path, monkeypatch):
    monkeypatch.delenv("REACHY_PROCESSING_SCOPE", raising=False)
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "us.json"))
    from reachy_subconscious_expression_app.core import user_settings as us
    us._cache["key"] = None
    us._cache["data"] = {}
    yield
    us._cache["key"] = None
    us._cache["data"] = {}


def test_registry_has_radio_control():
    s = reg.by_key("processing_scope")
    assert s is not None
    assert s.section == "audio"
    assert s.auto_save is True
    assert s.fields[0].type == "radio"
    assert s.fields[0].options == ["device", "lan", "cloud"]
    assert s.fields[0].option_labels == {
        "device": "On-device", "lan": "LAN", "cloud": "Cloud",
    }
    assert s.fields[0].option_help["device"]
    assert s.fields[0].option_help["lan"]
    assert s.fields[0].option_help["cloud"]
    assert s.get()["scope"] == "lan"
    assert s.get()["think_cue_device"] == "motion+sound"
    assert s.get()["think_cue_lan"] == "motion+sound"
    assert s.get()["think_cue_cloud"] == "off"


def test_config_roundtrip_and_state(tmp_path, monkeypatch):
    monkeypatch.delenv("REACHY_PROCESSING_SCOPE", raising=False)
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "us.json"))
    from reachy_subconscious_expression_app.core import user_settings as us
    us._cache["key"] = None
    us._cache["data"] = {}
    client = TestClient(server.app)
    r = client.get("/state")
    assert r.status_code == 200
    assert r.json()["processing_scope"] == "lan"
    plan = r.json()["processing_plan"]
    assert isinstance(plan, dict)
    assert "chat_llm" in plan
    assert plan["chat_llm"]["destination"] in ("lan", "device", "cloud", "unavailable")
    blob = str(plan)
    assert "10." not in blob
    assert "192.168" not in blob
    r = client.get("/config")
    assert r.status_code == 200
    rows = r.json()["settings"]
    keys = [s["key"] for s in rows]
    assert "processing_scope" in keys
    card = next(s for s in rows if s["key"] == "processing_scope")
    assert card["value"]["scope"] == "lan"
    assert card["value"]["think_cue_device"] == "motion+sound"
    assert card["value"]["think_cue_lan"] == "motion+sound"
    assert card["value"]["think_cue_cloud"] == "off"
    field = card["fields"][0]
    assert field["type"] == "radio"
    assert field["options"] == ["device", "lan", "cloud"]
    assert field["option_labels"]["device"] == "On-device"
    put = client.put("/config/processing_scope", json={"scope": "device"})
    assert put.status_code == 200
    assert ps.current() == "device"
    assert client.get("/state").json()["processing_scope"] == "device"
    cue = client.put("/config/processing_scope",
                     json={"think_cue_cloud": "motion"})
    assert cue.status_code == 200
    state = client.get("/state").json()
    assert state["think_cue"]["cloud"] == "motion"
    assert state["think_cue"]["scope"] == "device"
    us._cache["key"] = None


def test_settings_page_has_radio_fieldset_markup():
    client = TestClient(server.app)
    r = client.get("/settings")
    assert r.status_code == 200
    assert "f.type === 'radio'" in r.text
    assert "setting-radios" in r.text
    assert "<legend" in r.text
    assert 'type="radio"' in r.text
    assert "topbar-processing-scope" in r.text
    assert "setting-segment" not in r.text
    assert ":data-testid=\"'think-cue-' + o\"" in r.text
    assert "setting-radio__cue" in r.text
    assert "x-model=\"s.value['think_cue_' + o]\"" in r.text
