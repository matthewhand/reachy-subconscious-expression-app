"""Issue #56 (C6): the WebUI must not paint a dead guardian as live."""

from __future__ import annotations

import json
import time

import pytest

from reachy_subconscious_expression_app.core import live_contracts as lc


@pytest.fixture
def sfile(tmp_path, monkeypatch):
    p = tmp_path / "reachy-guardian-state.json"
    monkeypatch.setenv("REACHY_GUARDIAN_STATE_FILE", str(p))
    assert lc.guardian_state_file() == p
    return p


def _age(p, seconds):
    d = json.loads(p.read_text())
    d["updated_at"] = time.time() - seconds
    p.write_text(json.dumps(d))


def test_fresh_publish_is_online(sfile):
    lc.write_guardian_state("IDLE")
    d = lc.read_guardian_state()
    assert d["online"] is True
    assert lc.guardian_state_liveness(d) == "online"
    assert lc.read_live_guardian_state()["state"] == "IDLE"


def test_stale_file_reads_offline(sfile):
    lc.write_guardian_state("IDLE", guard_mode_engaged=True)
    _age(sfile, 600)
    assert lc.guardian_state_liveness(lc.read_guardian_state()) == "stale"
    assert lc.read_live_guardian_state() is None


def test_heartbeat_refreshes_without_resetting_since(sfile):
    lc.write_guardian_state("SLEEPING", since_ts=1000.0)
    _age(sfile, 600)
    assert lc.touch_guardian_heartbeat()
    d = lc.read_guardian_state()
    assert d["since_ts"] == 1000.0 and d["state"] == "SLEEPING"
    assert lc.guardian_state_liveness(d) == "online"


def test_heartbeat_noop_without_state(sfile):
    assert lc.touch_guardian_heartbeat() is False
    assert not sfile.exists()


def test_mark_stopped(sfile):
    lc.write_guardian_state("LISTENING")
    assert lc.mark_guardian_stopped()
    d = lc.read_guardian_state()
    assert d["online"] is False and d["state"] == "LISTENING"
    assert lc.guardian_state_liveness(d) == "stopped"
    assert lc.read_live_guardian_state() is None


def test_stale_cutoff_env(sfile, monkeypatch):
    lc.write_guardian_state("IDLE")
    _age(sfile, 30)
    assert lc.guardian_state_liveness(lc.read_guardian_state()) == "stale"
    monkeypatch.setenv("REACHY_GUARDIAN_STATE_STALE_S", "60")
    assert lc.guardian_state_liveness(lc.read_guardian_state()) == "online"


def test_webui_readers_report_offline(sfile):
    from reachy_subconscious_expression_app.webui import server
    from reachy_subconscious_expression_app.webui.routers.glance import resolve_live_mode
    from reachy_subconscious_expression_app.webui import state_source

    lc.write_guardian_state("IDLE", guard_mode_engaged=True)
    assert resolve_live_mode() == "guard"
    assert server._state_guardian()["online"] is True
    assert server._guard_mode_engaged() is True

    _age(sfile, 600)
    g = server._state_guardian()
    assert g["state"] == "unknown" and g["online"] is False
    assert g["liveness"] == "stale" and g["last_state"] == "IDLE"
    assert resolve_live_mode() is None
    assert server._guard_mode_engaged() is False   # camera gate fails closed
    assert state_source.signals_snapshot()["current_state"] == "unknown"

    lc.write_guardian_state("SLEEPING")
    lc.mark_guardian_stopped()
    assert server._state_guardian()["liveness"] == "stopped"
