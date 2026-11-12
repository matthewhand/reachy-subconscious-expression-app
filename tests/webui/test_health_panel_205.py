"""Issue #205: /health/panel card + JSON (family tier, read-only, no secrets)."""
from __future__ import annotations

import json
import re

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.core import obs_status as obs
from reachy_subconscious_expression_app.webui import health_panel as H
from reachy_subconscious_expression_app.webui import server

LAN = ("192.0.2.5", 12345)
TOKEN = "fam-token-203"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    obs.reset_for_tests()
    monkeypatch.setenv(obs.SOCKET_ENV, str(tmp_path / "none.sock"))
    yield
    obs.reset_for_tests()


@pytest.mark.parametrize("path", ["/health/panel", "/health/panel.json"])
def test_routes_are_family_tier(monkeypatch, path):
    monkeypatch.setenv("REACHY_AUTH_MODE", "enforce")
    monkeypatch.setenv("REACHY_TOKEN", TOKEN)
    c = TestClient(server.app, client=LAN)
    assert c.get(path).status_code == 401
    assert c.get(path, headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 200


def test_json_shape_without_guardian_feed():
    d = TestClient(server.app).get("/health/panel.json").json()
    assert set(d) >= {"guardian", "pipecat", "turns", "audio", "load", "live_feed"}
    assert d["live_feed"] is False and d["pipecat"] is None and d["turns"] == []
    assert set(d["guardian"]) >= {"state", "for_s", "sleep_locked", "estop",
                                  "motors", "antenna_torque"}
    assert set(d["load"]) >= {"cpu_per_core", "load_avg", "temp_c", "throttled", "ram_mb"}


def test_json_carries_live_snapshot_and_no_hosts_or_paths(monkeypatch, tmp_path):
    monkeypatch.setattr(obs, "_server_started", False)
    sock = tmp_path / "obs.sock"
    monkeypatch.setenv(obs.SOCKET_ENV, str(sock))
    monkeypatch.setenv(obs.LABEL_ENV, "staging")
    monkeypatch.setenv("REACHY_PIPECAT_URL", "http://192.0.2.9:7860/offer")
    assert obs.start_server(sock)
    obs.note_session_state("connected")
    obs.set_flag("antenna_torque", "on")
    obs.record_turn(heard="hi", reply="hello", stt_s=0.3, total_s=2.0)
    d = TestClient(server.app).get("/health/panel.json").json()
    assert d["live_feed"] and d["pipecat"]["label"] == "staging"
    assert d["guardian"]["antenna_torque"] == "on"
    assert d["turns"][0]["reply"] == "hello"
    blob = json.dumps(d)
    assert not re.search(r"\b\d{1,3}(\.\d{1,3}){3}\b", blob)
    assert "/home/" not in blob and "http" not in blob and str(tmp_path) not in blob


def test_build_panel_guardian_fields():
    g = {"online": True, "state": "IDLE", "statue": True, "since_ts": 100.0,
         "sleep_locked": True, "motor_estop": False}
    d = H.build_panel(g, {"motors_at_rest": False}, {"rms_now": 0.02},
                      {"antenna_torque": "off", "audio": {"mic_resyncs": 3}}, None, now=160.0)
    assert d["guardian"]["for_s"] == 60.0 and d["guardian"]["statue"]
    assert d["guardian"]["motors"] == "on" and d["guardian"]["antenna_torque"] == "off"
    assert d["audio"] == {"mic_resyncs": 3, "mic_rms": 0.02}


def test_parse_throttled_and_cpu_percent():
    assert H.parse_throttled("throttled=0x0") == {"raw": "0x0", "now": [], "since_boot": []}
    t = H.parse_throttled("throttled=0x50005")
    assert t["now"] == ["under-voltage", "throttled"]
    assert t["since_boot"] == ["under-voltage", "throttled"]
    assert H.parse_throttled("garbage") is None
    assert H.cpu_percent(None, [(100, 50)]) is None
    assert H.cpu_percent([(100, 50)], [(200, 75)]) == [75.0]


def test_robot_load_reads_proc(tmp_path):
    (tmp_path / "stat").write_text("cpu  1 2 3 4\ncpu0 10 0 0 90 0\ncpu1 50 0 0 50 0\n")
    (tmp_path / "loadavg").write_text("0.50 0.40 0.30 1/200 999\n")
    (tmp_path / "meminfo").write_text("MemTotal: 4096000 kB\nMemAvailable: 1024000 kB\n")
    (tmp_path / "temp").write_text("55123\n")
    H._cpu_prev.update(rows=None)
    out = H.robot_load(now=1.0, proc=tmp_path, thermal=tmp_path / "temp")
    assert out["cpu_per_core"] is None and out["load_avg"] == [0.5, 0.4, 0.3]
    assert out["temp_c"] == 55.1 and out["ram_mb"] == {"total": 4000, "used": 3000}
    (tmp_path / "stat").write_text("cpu  1 2 3 4\ncpu0 20 0 0 180 0\ncpu1 150 0 0 50 0\n")
    assert H.robot_load(now=2.0, proc=tmp_path, thermal=tmp_path / "temp")["cpu_per_core"] == [10.0, 100.0]
    (tmp_path / "temp").write_text("-5000\n")
    assert H.robot_load(now=3.0, proc=tmp_path, thermal=tmp_path / "temp")["temp_c"] == -5.0
    (tmp_path / "temp").write_text("junk")
    assert H.robot_load(now=4.0, proc=tmp_path, thermal=tmp_path / "temp")["temp_c"] is None


def test_page_is_static_shell_polling_only_while_visible():
    r = TestClient(server.app).get("/health/panel")
    assert r.status_code == 200
    html = r.text
    assert "visibilityState" in html and "2000" in html
    assert "method:" not in html and "POST" not in html
    assert "preview" in html
