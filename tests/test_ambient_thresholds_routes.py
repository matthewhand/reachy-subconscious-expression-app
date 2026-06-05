"""Contract tests for the editable ambient-noise classification thresholds.

GET exposes the current cutpoints + the five classes (range + the antenna
height each maps to); POST persists operator edits (FAMILY tier) and rejects
anything not four strictly-ascending values in [0, 1]. The persistent file is
redirected to ``tmp_path`` so nothing touches the real state dir.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.webui import server


@pytest.fixture
def client():
    return TestClient(server.app)


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setenv(
        "REACHY_AMBIENT_NOISE_THRESHOLDS_FILE", str(tmp_path / "th.json"))
    monkeypatch.delenv("REACHY_AMBIENT_NOISE_THRESHOLDS", raising=False)


def test_get_returns_thresholds_and_five_bands(client):
    r = client.get("/ambient_noise/thresholds")
    assert r.status_code == 200
    body = r.json()
    assert set(body["thresholds"]) == {"silent", "quiet", "normal", "loud"}
    bands = body["bands"]
    assert [b["name"] for b in bands] == [
        "silent", "quiet", "normal", "loud", "very_loud"]
    # Antenna baseline 50 % at silent, 100 % at very_loud.
    assert bands[0]["antenna_pct"] == 50
    assert bands[-1]["antenna_pct"] == 100
    # Ranges span [0, 1] contiguously.
    assert bands[0]["lo"] == 0.0
    assert bands[-1]["hi"] == 1.0


def test_post_valid_persists_and_reflects(client):
    r = client.post(
        "/ambient_noise/thresholds",
        json={"silent": 0.02, "quiet": 0.08, "normal": 0.2, "loud": 0.5})
    assert r.status_code == 200
    assert r.json()["ok"] is True
    g = client.get("/ambient_noise/thresholds").json()
    assert g["thresholds"]["loud"] == 0.5
    assert g["bands"][-1]["lo"] == 0.5  # very_loud now starts at 0.5


def test_post_non_ascending_is_400(client):
    r = client.post(
        "/ambient_noise/thresholds",
        json={"silent": 0.5, "quiet": 0.4, "normal": 0.3, "loud": 0.2})
    assert r.status_code == 400
    assert r.json()["ok"] is False


def test_post_out_of_range_is_400(client):
    r = client.post(
        "/ambient_noise/thresholds",
        json={"silent": 0.01, "quiet": 0.05, "normal": 0.15, "loud": 1.5})
    assert r.status_code == 400
