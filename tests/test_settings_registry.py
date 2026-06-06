"""The settings registry: snapshot shape + each setting's get/put round-trips.

The antenna + autosleep persistent files are redirected to ``tmp_path`` so the
registry's getters/setters operate hermetically.
"""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app import antenna, autosleep
from reachy_subconscious_expression_app.guard import boot as guard_boot
from reachy_subconscious_expression_app.webui import settings_registry as reg


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(antenna, "ANTENNA_LISTENING_FILE", tmp_path / "antenna")
    monkeypatch.setattr(autosleep, "AUTOSLEEP_FILE", tmp_path / "autosleep.json")
    monkeypatch.setattr(guard_boot, "GUARD_ON_BOOT_FILE", tmp_path / "guard-on-boot")


def test_snapshot_shape_and_defaults():
    snap = reg.snapshot()
    keys = [s["key"] for s in snap]
    assert "antenna" in keys and "autosleep" in keys and "guard_on_boot" in keys

    gob = next(s for s in snap if s["key"] == "guard_on_boot")
    assert gob["value"] == {"enabled": False}   # default off
    assert gob["auto_save"] is True

    ant = next(s for s in snap if s["key"] == "antenna")
    assert ant["auto_save"] is True
    assert ant["value"] == {"enabled": False}           # default off
    assert [f["name"] for f in ant["fields"]] == ["enabled"]
    assert ant["fields"][0]["type"] == "bool"

    aus = next(s for s in snap if s["key"] == "autosleep")
    assert aus["auto_save"] is False
    assert aus["value"] == {"enabled": False, "idle_s": autosleep.DEFAULT_IDLE_S}
    assert [f["name"] for f in aus["fields"]] == ["enabled", "idle_s"]
    assert aus["fields"][1]["enabled_by"] == "enabled"   # idle_s gated on enabled


def test_by_key():
    assert reg.by_key("antenna").key == "antenna"
    assert reg.by_key("nope") is None


def test_antenna_put_roundtrip():
    s = reg.by_key("antenna")
    ok, err = s.put({"enabled": True})
    assert ok is True and err == ""
    assert s.get() == {"enabled": True}


def test_antenna_put_bad_payload():
    ok, err = reg.by_key("antenna").put({})  # missing 'enabled'
    assert ok is False and err


def test_autosleep_put_roundtrip():
    s = reg.by_key("autosleep")
    ok, _ = s.put({"enabled": True, "idle_s": 90})
    assert ok is True
    assert s.get() == {"enabled": True, "idle_s": 90.0}


def test_autosleep_put_rejects_bad_values():
    s = reg.by_key("autosleep")
    assert s.put({"enabled": True, "idle_s": 0})[0] is False
    assert s.put({"enabled": True, "idle_s": "abc"})[0] is False
    assert s.put({"enabled": True})[0] is False           # missing idle_s


def test_view_survives_a_broken_getter():
    def _boom():
        raise RuntimeError("getter blew up")

    bad = reg.Setting(key="x", label="X", help="", fields=[],
                      get=_boom, put=lambda v: (True, ""))
    assert bad.view()["value"] == {}   # best-effort, no raise
