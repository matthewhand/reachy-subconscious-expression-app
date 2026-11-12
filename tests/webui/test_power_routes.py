"""M70 follow-up — WebUI power panel: /power route contracts + Settings panel.

The M70 substrate (power.py: read_manual_override / set_manual_override /
read_power_state / profile_from_contract) was complete but unused by the
WebUI. These tests pin the new GET /power (contract state: source, detector,
feature profile, override) and POST /power (persist a manual override:
ac | battery | auto, 400 on anything else), the FAMILY tier on the POST, and
the bespoke panel render on /settings.

The override + contract files are monkeypatched to tmp_path (same convention
as test_power.py) so nothing touches the real state dir or the live /tmp
contract.
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.behaviours import power as power_mod
from reachy_subconscious_expression_app.behaviours.power import PowerSource
from reachy_subconscious_expression_app.webui import server


@pytest.fixture(autouse=True)
def power_files(tmp_path, monkeypatch):
    """Isolate both power files per test (module attrs are read at call time)."""
    monkeypatch.setattr(power_mod, "MANUAL_OVERRIDE_FILE", tmp_path / "power-source")
    monkeypatch.setattr(power_mod, "POWER_STATE_FILE", tmp_path / "power-state.json")
    return tmp_path


@pytest.fixture
def client():
    return TestClient(server.app)


def write_contract(source: str) -> None:
    """Stand in for the controller's _write_contract."""
    from dataclasses import asdict
    power_mod.POWER_STATE_FILE.write_text(json.dumps({
        "source": source,
        "profile": asdict(power_mod.profile_for(PowerSource(source))),
        "ts": 1234567890.0,
    }))


# ---- GET /power -----------------------------------------------------------


def test_get_power_no_contract_safe_defaults(client):
    """Before the controller's first tick: unknown source, auto detector,
    AC's (safe) feature profile, no override."""
    r = client.get("/power")
    assert r.status_code == 200
    body = r.json()
    assert body["source"] is None and body["ts"] is None
    assert body["detector"] == "auto"
    assert body["override"] == "auto"
    assert body["profile"] == {
        "antenna_listening": True, "superior_wakeword": True,
        "superior_tts": True, "motor_control": True,
    }


def test_get_power_reflects_battery_contract(client):
    write_contract("battery")
    body = client.get("/power").json()
    assert body["source"] == "battery"
    assert body["ts"] == 1234567890.0
    assert body["profile"]["antenna_listening"] is False
    assert body["profile"]["superior_tts"] is False
    assert body["profile"]["motor_control"] is True  # never inert on battery


def test_get_power_reports_manual_override_detector(client):
    power_mod.set_manual_override("battery")
    body = client.get("/power").json()
    assert body["detector"] == "manual_override"
    assert body["override"] == "battery"


# ---- POST /power ----------------------------------------------------------


@pytest.mark.parametrize("value,expected_read", [
    ("ac", PowerSource.AC),
    ("battery", PowerSource.BATTERY),
    ("auto", None),
])
def test_post_power_valid_values_persist(client, value, expected_read):
    r = client.post("/power", json={"override": value})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "override": value}
    # persisted on disk + readable through the substrate API
    assert power_mod.MANUAL_OVERRIDE_FILE.read_text() == value
    assert power_mod.read_manual_override() == expected_read


def test_post_power_auto_clears_forced_choice(client):
    client.post("/power", json={"override": "battery"})
    assert power_mod.read_manual_override() == PowerSource.BATTERY
    r = client.post("/power", json={"override": "auto"})
    assert r.status_code == 200 and r.json()["override"] == "auto"
    assert power_mod.read_manual_override() is None


def test_post_power_round_trips_through_get(client):
    client.post("/power", json={"override": "ac"})
    body = client.get("/power").json()
    assert body["override"] == "ac" and body["detector"] == "manual_override"


def test_post_power_400_on_garbage_value(client):
    r = client.post("/power", json={"override": "solar"})
    assert r.status_code == 400
    body = r.json()
    assert body["ok"] is False and "solar" in body["error"]
    assert not power_mod.MANUAL_OVERRIDE_FILE.exists()  # nothing persisted


def test_post_power_422_on_unknown_or_missing_field(client):
    assert client.post("/power", json={"source": "ac"}).status_code == 422
    assert client.post("/power", json={}).status_code == 422


# ---- auth tier (POST is FAMILY, GET is public) ------------------------------

LAN_CLIENT = ("192.0.2.5", 12345)
FAMILY_TOKEN = "fam-token-deadbeef"


@pytest.fixture
def enforce(monkeypatch):
    monkeypatch.setenv("REACHY_AUTH_MODE", "enforce")
    monkeypatch.setenv("REACHY_TOKEN", FAMILY_TOKEN)


@pytest.fixture
def lan_client():
    return TestClient(server.app, client=LAN_CLIENT)


def test_get_power_requires_family_token(enforce, lan_client):
    assert lan_client.get("/power").status_code == 401
    response = lan_client.get("/power", headers={"Authorization": f"Bearer {FAMILY_TOKEN}"})
    assert response.status_code == 200
    assert "override" in response.json()


def test_post_power_401_without_token(enforce, lan_client):
    r = lan_client.post("/power", json={"override": "ac"})
    assert r.status_code == 401
    assert not power_mod.MANUAL_OVERRIDE_FILE.exists()


def test_post_power_200_with_family_token(enforce, lan_client):
    r = lan_client.post(
        "/power", json={"override": "ac"},
        headers={"Authorization": f"Bearer {FAMILY_TOKEN}"})
    assert r.status_code == 200 and r.json()["ok"] is True


# ---- Settings-page panel render ---------------------------------------------


def test_settings_page_renders_power_panel(client):
    """The bespoke panel is on /settings: source badge, profile readout,
    3-way override radio, Save, and the inline message span."""
    r = client.get("/settings")
    assert r.status_code == 200
    assert "/power" in r.text
    for tid in ("power-panel", "power-source", "power-profile",
                "power-override-auto", "power-override-ac",
                "power-override-battery", "power-save", "power-msg"):
        assert f'data-testid="{tid}"' in r.text, tid
    # the 3-way choice renders as native radios sharing one group
    assert r.text.count('name="power-override"') == 3
