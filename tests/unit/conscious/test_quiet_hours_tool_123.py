"""Issue #123 — LLM tool reads and sets quiet hours on the night-volume store."""

from __future__ import annotations

import asyncio

import pytest

from reachy_subconscious_expression_app.audio import night_volume as nv
from reachy_subconscious_expression_app.conscious import conv_settings_tool as cst


def _call(tool, **kw):
    return asyncio.new_event_loop().run_until_complete(tool(None, **kw))


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(nv, "STATE_FILE", tmp_path / "night-volume.json")
    for var in (nv.ENV_ENABLED, nv.ENV_START, nv.ENV_END, nv.ENV_PCT,
                nv.ENV_QUIET_NOTIF):
        monkeypatch.delenv(var, raising=False)


def test_quiet_hours_tool_is_installed_and_has_a_clear_schema():
    names = tuple(t.name for t in cst.build_tools())
    assert "quiet_hours" in names
    tool = next(t for t in cst.build_tools() if t.name == "quiet_hours")
    spec = tool.spec()
    assert spec["type"] == "function"
    blob = json_blob(spec)
    for bad in ("password", "api_key", "token", "wifi", "secret"):
        assert bad not in blob
    desc = spec["description"].lower()
    assert "quiet" in desc and "hour" in desc
    assert "start" in spec["parameters"]["properties"]
    assert "end" in spec["parameters"]["properties"]
    assert "volume_pct" in spec["parameters"]["properties"]
    assert "aloud" in spec["description"]


def json_blob(spec):
    import json
    return json.dumps(spec).lower()


def test_quiet_hours_read_returns_store():
    nv.set_config(enabled=True, start="20:00", end="08:00", volume_pct=12)
    tool = next(t for t in cst.build_tools() if t.name == "quiet_hours")
    r = _call(tool)
    assert r["ok"] is True
    assert r["start"] == "20:00" and r["end"] == "08:00"
    assert r["volume_pct"] == 12
    assert r["enabled"] is True
    assert "20:00" in r["say"] and "08:00" in r["say"]


def test_quiet_hours_set_writes_same_store_without_clobbering_omitted_pct():
    nv.set_config(enabled=True, start="22:00", end="07:00", volume_pct=9)
    tool = next(t for t in cst.build_tools() if t.name == "quiet_hours")
    r = _call(tool, start="21:15", end="06:45")
    assert r["ok"] is True
    cfg = nv.config()
    assert cfg["start"] == "21:15" and cfg["end"] == "06:45"
    assert cfg["volume_pct"] == 9
    assert "21:15" in r["say"]


def test_quiet_hours_set_volume_and_overnight_wrap():
    tool = next(t for t in cst.build_tools() if t.name == "quiet_hours")
    r = _call(tool, start="20:00", end="08:00", volume_pct=18)
    assert r["ok"] is True
    cfg = nv.config()
    assert cfg["start"] == "20:00" and cfg["end"] == "08:00"
    assert cfg["volume_pct"] == 18


def test_quiet_hours_rejects_bad_hhmm():
    tool = next(t for t in cst.build_tools() if t.name == "quiet_hours")
    r = _call(tool, start="25:00")
    assert r["ok"] is False
    assert nv.config()["start"] == nv.DEFAULT_START
