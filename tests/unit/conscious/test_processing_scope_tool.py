"""Voice set_processing_scope — schema, persist, no credentials."""

from __future__ import annotations

import asyncio
import json

import pytest

from reachy_subconscious_expression_app.conscious import conv_settings_tool as cst
from reachy_subconscious_expression_app.core import processing_scope as ps
from reachy_subconscious_expression_app.core import user_settings


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.delenv("REACHY_PROCESSING_SCOPE", raising=False)
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "us.json"))
    user_settings._cache["key"] = None
    user_settings._cache["data"] = {}
    ps.reset_unavailable_notice()
    yield
    user_settings._cache["key"] = None
    user_settings._cache["data"] = {}


def _call(tool, **kw):
    return asyncio.new_event_loop().run_until_complete(tool(None, **kw))


def test_set_processing_scope_persists_and_is_live():
    assert ps.current() == "lan"
    r = _call(cst.SetProcessingScopeTool(), scope="device")
    assert r["ok"] and r["processing_scope"] == "device"
    assert "robot only" in r["say"]
    assert ps.current() == "device"
    r = _call(cst.SetProcessingScopeTool(), scope="lan")
    assert r["ok"] and ps.current() == "lan"
    r = _call(cst.SetProcessingScopeTool(), scope="cloud")
    assert r["ok"] and ps.current() == "cloud"


def test_set_processing_scope_refuses_unknown():
    r = _call(cst.SetProcessingScopeTool(), scope="orbit")
    assert not r["ok"]
    assert ps.current() == "lan"


def test_report_settings_includes_scope():
    _call(cst.SetProcessingScopeTool(), scope="lan")
    r = _call(cst.ReportSettingsTool())
    assert r["ok"]
    assert r["processing_scope"] == "lan"
    assert "lan" in r["say"].lower()


def test_tool_spec_has_no_urls_or_secrets():
    spec = cst.SetProcessingScopeTool().spec()
    blob = json.dumps(spec).lower()
    assert spec["name"] == "set_processing_scope"
    assert "aloud" in spec["description"]
    for bad in ("password", "api_key", "token", "wifi", "url", "secret",
                "network"):
        assert bad not in blob
    assert "go to sleep" not in spec["description"].lower()
