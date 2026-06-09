"""The settings registry: snapshot shape + each setting's get/put round-trips.

The antenna + autosleep persistent files are redirected to ``tmp_path`` so the
registry's getters/setters operate hermetically.
"""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app import antenna, autosleep
from reachy_subconscious_expression_app.guard import boot as guard_boot
from reachy_subconscious_expression_app.guard import settings as guard_settings
from reachy_subconscious_expression_app.webui import settings_registry as reg


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(antenna, "ANTENNA_LISTENING_FILE", tmp_path / "antenna")
    monkeypatch.setattr(autosleep, "AUTOSLEEP_FILE", tmp_path / "autosleep.json")
    monkeypatch.setattr(guard_boot, "GUARD_ON_BOOT_FILE", tmp_path / "guard-on-boot")
    monkeypatch.setattr(
        guard_settings, "GUARD_SETTINGS_FILE", tmp_path / "guard-settings.json")
    for k in ("REACHY_GUARD_PAN_INTERVAL_S",
              "REACHY_GUARD_PAN_ANGLE_DEG",
              "REACHY_GUARD_EXPRESS_ON_DETECTION",
              "REACHY_GUARD_EXPRESS_ORDER",
              "REACHY_GUARD_STAND_UP_STRAIGHT",
              "REACHY_GUARD_GALLERY_ROTATE_UNIDENTIFIED"):
        monkeypatch.delenv(k, raising=False)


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


def test_guard_settings_in_snapshot_with_defaults():
    snap = reg.snapshot()
    keys = [s["key"] for s in snap]
    for k in ("guard_pan_interval", "guard_pan_angle", "guard_express",
              "guard_stand_up_straight", "guard_gallery_rotate_unidentified"):
        assert k in keys

    pan = next(s for s in snap if s["key"] == "guard_pan_interval")
    assert pan["value"] == {"seconds": 60.0}     # default 60s
    assert pan["auto_save"] is False             # numeric -> explicit save
    assert [f["name"] for f in pan["fields"]] == ["seconds"]

    ang = next(s for s in snap if s["key"] == "guard_pan_angle")
    assert ang["value"] == {"degrees": 34.0}     # default 34° (≈0.6 rad)
    assert ang["auto_save"] is False
    assert [f["name"] for f in ang["fields"]] == ["degrees"]

    ex = next(s for s in snap if s["key"] == "guard_express")
    assert ex["value"]["enabled"] is True        # default on
    assert ex["value"]["order"] == "random"
    assert ex["value"]["emotions"] == ex["value"]["choices"]  # all by default
    assert ex["auto_save"] is True

    st = next(s for s in snap if s["key"] == "guard_stand_up_straight")
    assert st["value"]["enabled"] is True        # default on
    assert [f["name"] for f in st["fields"]] == [
        "enabled", "neutral_head_up", "neutral_antenna_angle"]
    assert st["auto_save"] is False              # has numeric fields

    gr = next(s for s in snap if s["key"] == "guard_gallery_rotate_unidentified")
    assert gr["value"] == {"enabled": True}      # default on
    assert gr["auto_save"] is True


def test_guard_pan_interval_put_roundtrip_and_validation():
    s = reg.by_key("guard_pan_interval")
    ok, err = s.put({"seconds": 90})
    assert ok is True and err == ""
    assert s.get() == {"seconds": 90.0}
    assert s.put({"seconds": -1})[0] is False        # out of range
    assert s.put({})[0] is False                     # missing field


def test_guard_pan_angle_put_roundtrip_and_validation():
    s = reg.by_key("guard_pan_angle")
    assert s.put({"degrees": 45})[0] is True
    assert s.get() == {"degrees": 45.0}
    assert s.put({"degrees": 0})[0] is False         # below min
    assert s.put({})[0] is False                     # missing field


def test_guard_express_partial_puts():
    ex = reg.by_key("guard_express")
    assert ex.put({"enabled": False})[0] is True
    assert ex.get()["enabled"] is False
    assert ex.put({"order": "sequential"})[0] is True
    assert ex.get()["order"] == "sequential"
    pick = list(ex.get()["choices"][:1])
    assert ex.put({"emotions": pick})[0] is True
    assert ex.get()["emotions"] == pick
    assert ex.put({"order": "bogus"})[0] is False    # validated
    assert ex.put({})[0] is False                    # empty payload rejected


def test_guard_stand_partial_puts():
    st = reg.by_key("guard_stand_up_straight")
    assert st.put({"enabled": False})[0] is True
    assert st.get()["enabled"] is False
    assert st.put({"neutral_head_up": 0.1})[0] is True
    assert st.get()["neutral_head_up"] == 0.1
    assert st.put({"neutral_antenna_angle": 99})[0] is False  # out of range


def test_guard_stand_put_empty_payload_rejected():
    ok, err = reg._guard_stand_put({})
    assert ok is False and err


def test_guard_express_put_empty_payload_rejected():
    ok, err = reg._guard_express_put({})
    assert ok is False and err


def test_guard_gallery_rotate_put_roundtrip():
    gr = reg.by_key("guard_gallery_rotate_unidentified")
    assert gr.put({"enabled": False})[0] is True
    assert gr.get() == {"enabled": False}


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
