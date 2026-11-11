"""Issue #96 — conversation model switches Statue/Sleep via a tool, not phrases.

Semantics live in the tool schema (enum + descriptions). There is no keyword
or regex routing. Dispatch reuses the existing go_to_sleep signal and the
``statue_rest`` guardian verb.
"""
from __future__ import annotations

import ast
import asyncio
import inspect
import json
import sys
import types
from pathlib import Path

import pytest

from reachy_subconscious_expression_app.behaviours import estop_latch, sleep_lock
from reachy_subconscious_expression_app.conscious import conv_mode_tool as cmt
from reachy_subconscious_expression_app.conscious import conv_settings_tool as cst
from reachy_subconscious_expression_app.conscious.conv_sleep_tool import GoToSleepTool
from reachy_subconscious_expression_app.core import live_contracts
from reachy_subconscious_expression_app.subconscious import motor_state


def _call(tool, **kw):
    return asyncio.new_event_loop().run_until_complete(tool(None, **kw))


def _unlock():
    if sleep_lock.is_locked():
        sleep_lock.unlock(reason="test")
    if estop_latch.is_latched():
        estop_latch.clear(reason="test")


@pytest.fixture(autouse=True)
def _clean_latches(monkeypatch):
    # Suite default is REACHY_SLEEP_LOCK=off so sleep→wake tests stay hermetic.
    # These cases opt back in, matching test_statue_rest_89 / test_sleep_lock.
    monkeypatch.delenv("REACHY_SLEEP_LOCK", raising=False)
    monkeypatch.setenv("REACHY_SLEEP_LOCK", "on")
    _unlock()
    yield
    _unlock()


# ---- schema ----------------------------------------------------------------


def test_set_mode_schema_is_enum_function_spec():
    spec = cmt.SetModeTool().spec()
    assert spec["type"] == "function"
    assert spec["name"] == "set_mode"
    params = spec["parameters"]
    assert params["type"] == "object"
    mode = params["properties"]["mode"]
    assert mode["type"] == "string"
    assert set(mode["enum"]) == {"statue_rest", "sleep", "sleep_lock"}
    assert "mode" in params["required"]
    blob = json.dumps(spec).lower()
    for bad in ("password", "api_key", "token", "wifi", "ssid"):
        assert bad not in blob


def test_get_mode_schema_is_readonly():
    spec = cmt.GetModeTool().spec()
    assert spec["type"] == "function"
    assert spec["name"] == "get_mode"
    assert spec["parameters"]["type"] == "object"
    assert spec["parameters"].get("required") == []
    assert "read-only" in spec["description"].lower() or "readonly" in spec[
        "description"].lower() or "what mode" in spec["description"].lower()


def test_descriptions_map_free_phrasing_without_code_routes():
    """Example phrasings belong in the advertised description, not in dispatch."""
    desc = cmt.SetModeTool().description.lower()
    for phrase in ("take a break", "go stand still", "nap time",
                   "rest but keep an eye out", "lock sleep"):
        assert phrase in desc
    src = inspect.getsource(cmt.request_mode)
    for phrase in ("take a break", "go stand still", "nap time",
                   "rest but keep an eye out"):
        assert phrase not in src.lower()


def test_no_regex_or_keyword_routing_in_mode_module():
    src = Path(cmt.__file__).read_text()
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert all(alias.name != "re" for alias in node.names)
        if isinstance(node, ast.ImportFrom):
            assert node.module != "re"
    assert "re.compile" not in src
    assert "re.search" not in src
    assert "re.match" not in src
    assert "re.findall" not in src


def test_set_mode_returns_ok_say_like_settings_tools():
    r = _call(cmt.SetModeTool(sleep_signal=lambda reason, lock=False: True),
              mode="sleep")
    assert set(r) >= {"ok", "say"}
    assert r["ok"] is True
    assert r["say"]


def test_unknown_mode_is_refused_without_writing():
    calls = []
    r = _call(cmt.SetModeTool(
        sleep_signal=lambda *a, **k: calls.append("sleep") or True,
        statue_signal=lambda *a, **k: calls.append("statue") or True,
    ), mode="take a break")
    assert r["ok"] is False and r["say"]
    assert calls == []


# ---- dispatch to existing guardian verbs -----------------------------------


def test_statue_rest_writes_the_statue_rest_verb(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_GUARDIAN_REQUEST_FILE", str(tmp_path / "req.txt"))
    r = _call(cmt.SetModeTool(), mode="statue_rest", reason="break")
    assert r["ok"] is True
    assert "rest" in r["say"].lower() or "still" in r["say"].lower()
    assert live_contracts.drain_guardian_requests(
        live_contracts.guardian_request_file()) == [
            (live_contracts.VERB_STATUE_REST, None)]


def test_sleep_reuses_go_to_sleep_signal():
    calls = []

    def _sig(reason, lock=False):
        calls.append((reason, lock))
        return True

    r = _call(cmt.SetModeTool(sleep_signal=_sig), mode="sleep",
              reason="nap time")
    assert r["ok"] is True
    assert calls == [("nap time", False)]


def test_sleep_lock_reuses_go_to_sleep_lock_signal():
    calls = []

    def _sig(reason, lock=False):
        calls.append((reason, lock))
        return True

    r = _call(cmt.SetModeTool(sleep_signal=_sig), mode="sleep_lock",
              reason="stay down")
    assert r["ok"] is True
    assert calls == [("stay down", True)]
    assert "lock" in r["say"].lower()


def test_default_sleep_path_writes_plain_sleep_verb(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_GUARDIAN_REQUEST_FILE", str(tmp_path / "req.txt"))
    r = _call(cmt.SetModeTool(), mode="sleep")
    assert r["ok"] is True
    assert live_contracts.drain_guardian_requests(
        live_contracts.guardian_request_file()) == [("sleep", "plain")]


def test_go_to_sleep_is_thin_alias_of_set_mode(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_GUARDIAN_REQUEST_FILE", str(tmp_path / "req.txt"))
    out = _call(GoToSleepTool(), reason="bye")
    assert out["status"] == "sleeping"
    assert live_contracts.drain_guardian_requests(
        live_contracts.guardian_request_file()) == [("sleep", "plain")]


def test_go_to_sleep_lock_alias_writes_lock_arg(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_GUARDIAN_REQUEST_FILE", str(tmp_path / "req.txt"))
    out = _call(GoToSleepTool(), reason="bye", lock=True)
    assert out["status"] == "sleeping_locked"
    assert live_contracts.drain_guardian_requests(
        live_contracts.guardian_request_file()) == [("sleep", "lock")]


def test_set_mode_does_not_write_terminate_conv(tmp_path, monkeypatch):
    """Conversation end is the existing sleep / statue_rest guardian path."""
    monkeypatch.setenv("REACHY_GUARDIAN_REQUEST_FILE", str(tmp_path / "req.txt"))
    _call(cmt.SetModeTool(), mode="statue_rest")
    verbs = live_contracts.drain_guardian_requests(
        live_contracts.guardian_request_file())
    assert live_contracts.VERB_TERMINATE_CONV not in {v for v, _ in verbs}


def test_description_tells_model_to_speak_then_end():
    d = cmt.SetModeTool().description.lower()
    assert "aloud" in d or "speak" in d
    assert "conversation" in d


# ---- refusals --------------------------------------------------------------


def test_refuses_under_sleep_lock_without_writing():
    sleep_lock.lock(reason="test")
    calls = []
    r = _call(cmt.SetModeTool(
        sleep_signal=lambda *a, **k: calls.append("s") or True,
        statue_signal=lambda *a, **k: calls.append("z") or True,
    ), mode="statue_rest")
    assert r["ok"] is False
    assert "lock" in r["say"].lower()
    assert calls == []


def test_refuses_under_estop_without_writing():
    estop_latch.latch(reason="test")
    calls = []
    r = _call(cmt.SetModeTool(
        sleep_signal=lambda *a, **k: calls.append("s") or True,
        statue_signal=lambda *a, **k: calls.append("z") or True,
    ), mode="sleep")
    assert r["ok"] is False
    assert "e-stop" in r["say"].lower() or "estop" in r["say"].lower()
    assert calls == []


def test_go_to_sleep_alias_refuses_under_estop():
    estop_latch.latch(reason="test")
    out = _call(GoToSleepTool(sleep_signal=lambda *a, **k: True))
    assert out["status"] == "error"
    assert "e-stop" in out["detail"].lower() or "estop" in out["detail"].lower()


def test_signal_failure_is_spoken():
    r = _call(cmt.SetModeTool(sleep_signal=lambda *a, **k: False), mode="sleep")
    assert r["ok"] is False and r["say"]


# ---- get_mode / report_settings --------------------------------------------


def test_get_mode_reports_sleep_lock():
    sleep_lock.lock(reason="test")
    r = _call(cmt.GetModeTool())
    assert r["ok"] is True
    assert r["mode"] == "sleep_lock"
    assert "lock" in r["say"].lower()


def test_get_mode_reports_sleep_from_guardian_state(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_GUARDIAN_STATE_FILE", str(tmp_path / "gs.json"))
    live_contracts.write_guardian_state("SLEEPING", sleep_locked=False)
    r = _call(cmt.GetModeTool())
    assert r["ok"] is True
    assert r["mode"] == "sleep"
    assert "sleep" in r["say"].lower()


def test_get_mode_reports_statue_rest(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_GUARDIAN_STATE_FILE", str(tmp_path / "gs.json"))
    monkeypatch.setenv("REACHY_MOTOR_STATE_FILE", str(tmp_path / "ms.json"))
    live_contracts.write_guardian_state("IDLE", sleep_locked=False)
    motor_state.write_motors_resting()
    r = _call(cmt.GetModeTool())
    assert r["ok"] is True
    assert r["mode"] == "statue_rest"


def test_get_mode_reports_chat_while_speaking(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_GUARDIAN_STATE_FILE", str(tmp_path / "gs.json"))
    live_contracts.write_guardian_state("SPEAKING")
    r = _call(cmt.GetModeTool())
    assert r["ok"] is True
    assert r["mode"] == "chat"


def test_report_settings_includes_current_mode():
    r = _call(cst.ReportSettingsTool())
    assert r["ok"] is True
    assert "mode" in r
    assert r["mode"]
    assert r["say"]


# ---- registry --------------------------------------------------------------


def test_mode_tools_are_on_the_settings_install_seam():
    names = tuple(t.name for t in cst.build_tools())
    assert "set_mode" in names
    assert "get_mode" in names


def test_install_adds_mode_tools_to_conv_registry(monkeypatch):
    core = types.ModuleType("core_tools")
    core.ALL_TOOLS = {"camera": object()}
    core.ALL_TOOL_SPECS = [{"name": "camera"}]
    pkg = types.ModuleType("reachy_mini_conversation_app")
    tools = types.ModuleType("reachy_mini_conversation_app.tools")
    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app", pkg)
    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app.tools", tools)
    monkeypatch.setitem(
        sys.modules, "reachy_mini_conversation_app.tools.core_tools", core)
    tok = cst.install_settings_tools()
    assert "set_mode" in core.ALL_TOOLS
    assert "get_mode" in core.ALL_TOOLS
    assert {s["name"] for s in core.ALL_TOOL_SPECS} >= {"set_mode", "get_mode"}
    cst.remove_settings_tools(tok)
    assert set(core.ALL_TOOLS) == {"camera"}
