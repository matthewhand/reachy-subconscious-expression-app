"""Voice set_voice_mode — schema enum, persist, no credentials or URLs."""

from __future__ import annotations

import asyncio
import json

import pytest

from reachy_subconscious_expression_app.conscious import conv_settings_tool as cst
from reachy_subconscious_expression_app.conversation import voice_mode as vm
from reachy_subconscious_expression_app.core import user_settings


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "us.json"))
    user_settings._cache["key"] = None
    user_settings._cache["data"] = {}
    yield
    user_settings._cache["key"] = None
    user_settings._cache["data"] = {}


def _call(tool, **kw):
    return asyncio.new_event_loop().run_until_complete(tool(None, **kw))


def test_set_voice_mode_persists_and_is_live():
    assert vm.current() == vm.MODE_LOCAL
    r = _call(cst.SetVoiceModeTool(), mode="pipecat_fast")
    assert r["ok"] and r["voice_mode"] == "pipecat_fast"
    assert "fast" in r["say"].lower()
    assert vm.current() == vm.MODE_PIPECAT
    r = _call(cst.SetVoiceModeTool(), mode="diarize")
    assert r["ok"] and vm.current() == vm.MODE_DIARIZE
    r = _call(cst.SetVoiceModeTool(), mode="auto")
    assert r["ok"] and vm.current() == vm.MODE_AUTO
    assert "active pipeline" in r["say"].lower()
    r = _call(cst.SetVoiceModeTool(), mode="local")
    assert r["ok"] and vm.current() == vm.MODE_LOCAL


def test_set_voice_mode_refuses_unknown():
    r = _call(cst.SetVoiceModeTool(), mode="whisper")
    assert not r["ok"]
    assert vm.current() == vm.MODE_LOCAL


def test_report_settings_includes_voice_mode():
    _call(cst.SetVoiceModeTool(), mode="diarize")
    r = _call(cst.ReportSettingsTool())
    assert r["ok"]
    assert r["voice_mode"] == "diarize"
    assert "diarize" in r["say"].lower() or "speaker" in r["say"].lower()


def test_tool_spec_has_no_urls_or_secrets_or_keyword_list():
    spec = cst.SetVoiceModeTool().spec()
    blob = json.dumps(spec).lower()
    assert spec["name"] == "set_voice_mode"
    assert "aloud" in spec["description"]
    assert set(spec["parameters"]["properties"]["mode"]["enum"]) == {
        "local", "auto", "pipecat_fast", "diarize", "haru",
    }
    for bad in ("password", "api_key", "token", "wifi", "url", "secret",
                "network"):
        assert bad not in blob
    # Semantics live in the enum, not a phrase list.
    assert "if they say" not in spec["description"].lower()
    assert "keyword" not in spec["description"].lower()
