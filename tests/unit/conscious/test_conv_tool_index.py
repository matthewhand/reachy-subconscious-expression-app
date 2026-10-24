"""Hybrid tool index (hot native tools + compact catalog + run_tool).

TDD for the LAN/device prompt shrink: a small HOT set stays native with
full schemas; every other tool is one deterministic index line; run_tool
dispatches to the real implementation after schema validation.
"""

from __future__ import annotations

import inspect
import json
import sys
import types

import pytest

from reachy_subconscious_expression_app.conscious import conv_tool_index as cti
from reachy_subconscious_expression_app.core import processing_scope as ps
from reachy_subconscious_expression_app.core import user_settings as us


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.delenv("REACHY_TOOL_INDEX", raising=False)
    monkeypatch.delenv("REACHY_HOT_TOOLS", raising=False)
    monkeypatch.delenv("REACHY_PROCESSING_SCOPE", raising=False)
    monkeypatch.delenv("REACHY_DEVICE_LLM_TOOLS", raising=False)
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "user-settings.json"))
    us._cache["key"] = None
    us._cache["data"] = {}
    ps.reset_unavailable_notice()
    yield
    us._cache["key"] = None
    us._cache["data"] = {}
    ps.reset_unavailable_notice()


@pytest.fixture
def fake_core(monkeypatch):
    pkg = types.ModuleType("reachy_mini_conversation_app")
    tools_pkg = types.ModuleType("reachy_mini_conversation_app.tools")
    core = types.ModuleType("reachy_mini_conversation_app.tools.core_tools")
    core.ALL_TOOLS = {}
    core.ALL_TOOL_SPECS = []
    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app", pkg)
    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app.tools", tools_pkg)
    monkeypatch.setitem(
        sys.modules, "reachy_mini_conversation_app.tools.core_tools", core
    )
    return core


def _spec(name, description="Does a thing.", properties=None, required=None,
          *, function_wrap=False):
    props = properties if properties is not None else {}
    parameters = {"type": "object", "properties": props,
                  "required": list(required or [])}
    raw = {
        "type": "function",
        "name": name,
        "description": description,
        "parameters": parameters,
    }
    if function_wrap:
        return {
            "type": "function",
            "function": {
                "name": name,
                "description": description,
                "parameters": parameters,
            },
        }
    return raw


def _fat_specs(n=37):
    specs = []
    names = [
        "go_to_sleep", "silence", "set_volume_preference", "set_mode",
        "get_mode", "camera", "audio_control", "enter_guard",
        "unlock_sleep", "set_idle_rest_time", "set_idle_sleep_time",
        "set_noise_wake", "set_wake_listening", "set_wake_words",
        "set_processing_scope", "set_think_cue", "report_settings",
        "sleep_quiet", "quiet_hours", "query_user_guide",
        "describe_current_expression", "delegate_to_agent",
        "submit_agent_task", "desk_ping", "provider_mode",
        "home_assistant_get_states", "home_assistant_call_service",
    ]
    while len(names) < n:
        names.append(f"extra_tool_{len(names):02d}")
    hot = {"go_to_sleep", "silence", "set_volume_preference"}
    for name in names[:n]:
        if name in hot:
            desc = f"{name.replace('_', ' ').capitalize()} in one short sentence."
        else:
            desc = (
                f"{name.replace('_', ' ').capitalize()} in one short sentence. "
                + (
                    "Long help essay the realtime model used to receive in "
                    "full on every turn, including examples, refusals, and "
                    "confirmation instructions that balloon the prompt. " * 8
                )
            )
        props = {
            "reason": {"type": "string"},
            "value": {"type": "integer", "minimum": 0, "maximum": 100},
            "flag": {"type": "boolean"},
        }
        if name not in hot:
            props["reason"] = {"type": "string", "description": "why " * 20}
        specs.append(_spec(
            name,
            description=desc,
            properties=props,
            required=["value"],
        ))
    return specs


class _Probe:
    def __init__(self, name, result=None, schema=None):
        self.name = name
        self.calls = []
        self._result = result if result is not None else {"ok": True, "ran": name}
        self.description = f"{name} probe tool."
        self.parameters_schema = schema or {
            "type": "object",
            "properties": {
                "percent": {"type": "integer"},
                "reason": {"type": "string"},
            },
            "required": ["percent"],
        }

    def spec(self):
        return {
            "type": "function",
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters_schema,
        }

    async def __call__(self, deps=None, **kwargs):
        self.calls.append((deps, dict(kwargs)))
        return self._result


def _index_names_and_headers(text: str) -> tuple[list[str], list[str], dict[str, list[str]]]:
    headers: list[str] = []
    names: list[str] = []
    by_cat: dict[str, list[str]] = {}
    current = None
    for line in text.splitlines():
        if line.startswith("### "):
            current = line[4:].strip()
            headers.append(current)
            by_cat.setdefault(current, [])
            continue
        if "(" in line:
            name = line.split("(", 1)[0]
            names.append(name)
            if current is not None:
                by_cat.setdefault(current, []).append(name)
    return names, headers, by_cat


def test_index_generation_is_byte_stable_and_sorted():
    specs = list(reversed(_fat_specs(12)))
    a = cti.compact_tool_index(specs)
    b = cti.compact_tool_index(list(reversed(specs)))
    c = cti.compact_tool_index(specs)
    assert a == b == c
    assert a.encode("utf-8") == b.encode("utf-8")
    names, headers, by_cat = _index_names_and_headers(a)
    assert names
    assert len(names) == len(set(names))
    assert headers
    order = list(cti.CATEGORY_ORDER)
    assert all(h in order for h in headers)
    assert [order.index(h) for h in headers] == sorted(order.index(h) for h in headers)
    for bucket in by_cat.values():
        assert bucket == sorted(bucket)


def test_index_header_and_run_tool_routing_cues():
    specs = _fat_specs(16)
    idx = cti.compact_tool_index(
        specs, exclude=set(cti.hot_tool_names()) | {cti.RUN_TOOL_NAME, cti.LOOKUP_TOOL_NAME},
    )
    prompt = cti.inject_index("You are Reachy, a friendly robot.", idx)
    low = prompt.lower()
    assert "not available directly" in low
    assert "run_tool" in prompt
    assert "set_idle_sleep_time" in prompt
    assert "minutes" in low
    assert "### settings" in prompt
    assert "### mode" in prompt
    run_desc = (cti.RUN_TOOL_SPEC.get("description") or "").lower()
    assert "run_tool" in run_desc or "catalog" in run_desc
    assert "set_idle_sleep_time" in run_desc
    assert "example" in run_desc


def test_run_tool_is_advertised_first():
    native = cti.advertised_native_specs(_fat_specs(10), destination="lan")
    names = [cti.spec_name(s) for s in native]
    assert names[0] == cti.RUN_TOOL_NAME
    assert "set_volume_preference" in names
    assert names[-1] == cti.LOOKUP_TOOL_NAME


def test_hot_volume_ad_is_narrowly_scoped():
    native = cti.advertised_native_specs(_fat_specs(8), destination="lan")
    vol = next(s for s in native if cti.spec_name(s) == "set_volume_preference")
    desc = cti.spec_description(vol)
    low = desc.lower()
    assert "only" in low
    assert "loudness" in low or "volume" in low
    assert "speaker" in low
    assert "in one short sentence" not in low
    assert "never use this for idle" in low or "not for idle" in low
    assert "louder" in low or "quieter" in low


def test_recover_run_tool_call_splits_leaked_markup():
    leaked = 'audio_control</parameter><parameter=args>{"volume_delta": -5}'
    name, args = cti.recover_run_tool_call(leaked, {})
    assert name == "audio_control"
    assert args == {"volume_delta": -5}
    name2, args2 = cti.recover_run_tool_call(leaked, {"volume_delta": -1})
    assert name2 == "audio_control"
    assert args2 == {"volume_delta": -1}
    clean, empty = cti.recover_run_tool_call("audio_control", {})
    assert clean == "audio_control"
    assert empty == {}
    odd, odd_args = cti.recover_run_tool_call("tool<v2>", {})
    assert odd == "tool<v2>"
    assert odd_args == {}


@pytest.mark.asyncio
async def test_run_tool_recovers_leaked_parameter_markup(fake_core):
    leaked = 'audio_control</parameter><parameter=args>{"volume_delta": -5}'
    probe = _Probe(
        "audio_control",
        result={"ok": True, "volume_pct": 45},
        schema={
            "type": "object",
            "properties": {"volume_delta": {"type": "integer"}},
            "required": [],
        },
    )
    fake_core.ALL_TOOLS = {probe.name: probe}
    fake_core.ALL_TOOL_SPECS = [probe.spec()]
    out = await cti.dispatch_run_tool(
        deps="deps-token", name=leaked, args={}, destination="lan",
    )
    assert out.get("ok") is True
    assert probe.calls == [("deps-token", {"volume_delta": -5})]


def test_audio_control_index_defers_louder_quieter_to_native_volume():
    spec = _spec(
        "audio_control",
        description=(
            "Control speaker volume and movement/animation sound effects (SFX). "
            "Call this to set volume to an exact percentage."
        ),
        properties={
            "volume": {"type": "integer"},
            "volume_delta": {"type": "integer"},
            "sfx_enabled": {"type": "boolean"},
        },
    )
    line = cti.index_line(spec)
    low = line.lower()
    assert line.startswith("audio_control(")
    assert "sfx" in low
    assert "set_volume_preference" in line or "louder" in low


def _load_eval_harness():
    from pathlib import Path
    import importlib.util

    path = Path(__file__).resolve().parents[3] / "scripts" / "eval_tool_index.py"
    spec = importlib.util.spec_from_file_location("eval_tool_index", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return path, mod


def test_eval_harness_import_does_not_mutate_sys_path():
    import sys

    before = list(sys.path)
    _path, _mod = _load_eval_harness()
    assert sys.path == before


def test_eval_harness_chosen_call_ignores_empty_function_dict():
    _path, mod = _load_eval_harness()
    name, args = mod.chosen_call({
        "choices": [{
            "message": {
                "tool_calls": [{
                    "name": "stale_top_level",
                    "function": {},
                }],
            },
        }],
    })
    assert name == ""
    assert args == {}


def test_eval_harness_script_is_env_only(monkeypatch):
    import re

    path, mod = _load_eval_harness()
    src = path.read_text(encoding="utf-8")
    assert "REACHY_LAN_BASE_URL" in src
    assert "REACHY_LAN_LLM_URL" in src or "LOCAL_LLM_URL" in src
    assert "set_idle_sleep_time" in src
    private_ip = re.compile(
        r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
        r"|192\.168\.\d{1,3}\.\d{1,3}"
        r"|172\.(?:1[6-9]|2\d|3[0-1])\.\d{1,3}\.\d{1,3})\b"
    )
    assert not private_ip.search(src)
    for name in (
        "REACHY_LAN_BASE_URL", "REACHY_LAN_PROXY_URL",
        "REACHY_LAN_LLM_URL", "LOCAL_LLM_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    utterance = "Set your idle sleep time to 5 minutes"
    assert any(c["utterance"] == utterance for c in mod.CASES)
    idle = next(c for c in mod.CASES if c["utterance"] == utterance)
    assert idle["expect_tool"] == "run_tool"
    assert idle.get("expect_name") == "set_idle_sleep_time"
    assert mod.resolve_eval_url() in (None, "")
    monkeypatch.setenv("REACHY_LAN_BASE_URL", "http://litellm.example:8000/v1")
    url = mod.resolve_eval_url()
    assert url and url.startswith("http://litellm.example")
    assert "chat/completions" in url
    assert not mod.case_matches(
        idle, "set_volume_preference", {"percent": 70},
    )
    assert mod.case_matches(
        idle, "run_tool", {"name": "set_idle_sleep_time", "args": {"minutes": 5}},
    )
    quieter = "turn the volume down a bit"
    assert any(c["utterance"] == quieter for c in mod.CASES)
    vol = next(c for c in mod.CASES if c["utterance"] == quieter)
    assert mod.case_matches(vol, "set_volume_preference", {"percent": 40})
    assert mod.case_matches(
        vol, "run_tool", {"name": "audio_control", "args": {"volume_delta": -5}},
    )
    assert not mod.case_matches(vol, "silence", {})
    assert "expect_tool" not in vol
    label = mod.expected_label(vol)
    assert "set_volume_preference" in label
    assert "audio_control" in label
    assert mod.expected_label(idle) == "run_tool name=set_idle_sleep_time"


def test_index_line_uses_name_args_and_short_purpose():
    spec = _spec(
        "set_volume_preference",
        description=(
            "Set the preferred speaker volume (5 to 100 percent): "
            "applied now and restored whenever Reachy wakes."
        ),
        properties={"percent": {"type": "integer", "minimum": 5, "maximum": 100}},
        required=["percent"],
    )
    line = cti.index_line(spec)
    assert line.startswith("set_volume_preference(percent: integer)")
    assert " - " in line
    purpose = line.split(" - ", 1)[1]
    assert "volume" in purpose.lower()
    assert "restored whenever" not in purpose
    wrapped = _spec(
        "set_mode",
        description="Switch Reachy's rest mode, then end this conversation.",
        properties={"mode": {"type": "string", "enum": ["sleep", "statue_rest"]}},
        function_wrap=True,
    )
    wline = cti.index_line(wrapped)
    assert wline.startswith("set_mode(mode: string)")
    assert "rest mode" in wline


def test_hot_tools_default_and_env_override(monkeypatch):
    assert cti.hot_tool_names() == (
        "go_to_sleep", "silence", "set_volume_preference",
    )
    monkeypatch.setenv("REACHY_HOT_TOOLS", "go_to_sleep, set_mode")
    assert cti.hot_tool_names() == ("go_to_sleep", "set_mode")


def test_flag_defaults_on_for_lan_and_device_off_for_cloud():
    assert ps.current() == "lan"
    assert cti.tool_index_enabled() is True
    assert cti.tool_index_enabled(destination="lan") is True
    assert cti.tool_index_enabled(destination="device") is True
    ps.set_scope("cloud")
    assert cti.tool_index_enabled() is False
    assert cti.tool_index_enabled(destination="cloud") is False


def test_flag_env_overrides_scope_default(monkeypatch):
    ps.set_scope("lan")
    monkeypatch.setenv("REACHY_TOOL_INDEX", "0")
    assert cti.tool_index_enabled(destination="lan") is False
    monkeypatch.setenv("REACHY_TOOL_INDEX", "1")
    ps.set_scope("cloud")
    assert cti.tool_index_enabled(destination="cloud") is True


def test_compact_index_excludes_hot_and_meta_tools():
    specs = _fat_specs(10)
    text = cti.compact_tool_index(specs, exclude=set(cti.hot_tool_names()) | {
        cti.RUN_TOOL_NAME, cti.LOOKUP_TOOL_NAME,
    })
    for hot in cti.hot_tool_names():
        assert not any(line.startswith(hot + "(") for line in text.splitlines())
    assert cti.RUN_TOOL_NAME not in text
    assert cti.LOOKUP_TOOL_NAME not in text
    assert "set_mode(" in text


@pytest.mark.asyncio
async def test_run_tool_dispatches_to_real_implementation(fake_core):
    probe = _Probe("set_volume_preference", result={"ok": True, "volume_pct": 40})
    fake_core.ALL_TOOLS = {probe.name: probe}
    fake_core.ALL_TOOL_SPECS = [probe.spec()]
    out = await cti.dispatch_run_tool(
        deps="deps-token",
        name="set_volume_preference",
        args={"percent": 40, "reason": "quieter"},
        destination="lan",
    )
    assert out.get("ok") is True
    assert out.get("volume_pct") == 40
    assert probe.calls == [("deps-token", {"percent": 40, "reason": "quieter"})]


@pytest.mark.asyncio
async def test_validation_error_returns_full_schema(fake_core):
    probe = _Probe("set_volume_preference")
    fake_core.ALL_TOOLS = {probe.name: probe}
    fake_core.ALL_TOOL_SPECS = [probe.spec()]
    out = await cti.dispatch_run_tool(
        deps=None, name="set_volume_preference", args={"reason": "no percent"},
        destination="lan",
    )
    assert out.get("ok") is False
    assert out.get("error")
    schema = out.get("schema") or out.get("parameters") or {}
    props = schema.get("properties") or (schema.get("parameters") or {}).get("properties")
    assert props and "percent" in props
    assert probe.calls == []


@pytest.mark.asyncio
async def test_unknown_tool_error_includes_schema_or_known(fake_core):
    probe = _Probe("silence")
    fake_core.ALL_TOOLS = {probe.name: probe}
    fake_core.ALL_TOOL_SPECS = [probe.spec()]
    out = await cti.dispatch_run_tool(
        deps=None, name="not_a_real_tool", args={}, destination="lan",
    )
    assert out.get("ok") is False
    assert out.get("error")
    assert out.get("schema") or out.get("known") or out.get("known_tools")
    assert probe.calls == []


@pytest.mark.asyncio
async def test_mode_gating_refuses_device_disallowed_tool(fake_core, monkeypatch):
    monkeypatch.setenv("REACHY_DEVICE_LLM_TOOLS", "go_to_sleep,set_volume_preference")
    blocked = _Probe("enter_guard", result={"ok": True, "should_not": True})
    fake_core.ALL_TOOLS = {blocked.name: blocked}
    fake_core.ALL_TOOL_SPECS = [blocked.spec()]
    out = await cti.dispatch_run_tool(
        deps=None, name="enter_guard", args={}, destination="device",
    )
    assert out.get("ok") is False
    assert blocked.calls == []
    schema = out.get("schema") or {}
    assert schema.get("name") == "enter_guard" or "enter_guard" in json.dumps(out)


@pytest.mark.asyncio
async def test_lookup_tool_returns_full_schema(fake_core):
    probe = _Probe("set_mode")
    fake_core.ALL_TOOLS = {probe.name: probe}
    fake_core.ALL_TOOL_SPECS = [probe.spec()]
    out = cti.lookup_tool_result("set_mode", destination="lan")
    assert out.get("ok") is True
    assert (out.get("name") == "set_mode") or (
        (out.get("schema") or {}).get("name") == "set_mode"
    )
    blob = json.dumps(out)
    assert "percent" in blob or "reason" in blob or "parameters" in blob


def test_native_advertisement_keeps_hot_tools_and_meta():
    specs = _fat_specs(20)
    native = cti.advertised_native_specs(specs, destination="lan")
    names = [cti.spec_name(s) for s in native]
    for hot in cti.hot_tool_names():
        assert hot in names
    assert cti.RUN_TOOL_NAME in names
    assert cti.LOOKUP_TOOL_NAME in names
    assert "set_mode" not in names
    assert "enter_guard" not in names
    run = next(s for s in native if cti.spec_name(s) == cti.RUN_TOOL_NAME)
    params = cti.spec_parameters(run)
    props = params.get("properties") or {}
    assert "name" in props
    assert "args" in props


def test_flag_off_returns_full_native_specs(monkeypatch):
    monkeypatch.setenv("REACHY_TOOL_INDEX", "0")
    specs = _fat_specs(12)
    native = cti.advertised_native_specs(specs, destination="lan")
    names = [cti.spec_name(s) for s in native]
    assert "set_mode" in names
    assert "enter_guard" in names
    assert cti.RUN_TOOL_NAME not in names
    assert len(names) >= 12


def test_prompt_size_drops_for_lan_default_mode():
    specs = _fat_specs(37)
    full = cti.measure_advertisement(specs, destination="lan", enabled=False)
    hybrid = cti.measure_advertisement(specs, destination="lan", enabled=True)
    assert full["spec_bytes"] > hybrid["spec_bytes"]
    assert hybrid["spec_bytes"] * 2 < full["spec_bytes"]
    assert hybrid["approx_tokens"] < 1500
    assert full["approx_tokens"] > 2500
    assert hybrid["native_tool_count"] <= 6


def test_inject_index_is_byte_stable():
    specs = _fat_specs(8)
    idx = cti.compact_tool_index(specs, exclude=set(cti.hot_tool_names()))
    base = "You are Reachy, a friendly robot."
    a = cti.inject_index(base, idx)
    b = cti.inject_index(base, idx)
    assert a == b
    assert idx in a
    assert a.startswith(base)


def test_no_keyword_matching_in_module():
    src = inspect.getsource(cti)
    low = src.lower()
    for phrase in ("go to sleep", "nap time", "goodnight"):
        assert phrase not in low
    for fn in ("re.search", "re.match", "re.findall", "re.compile"):
        assert fn not in src


def test_validate_args_treats_explicit_null_as_present():
    schema = {
        "type": "object",
        "properties": {"reason": {}},
        "required": ["reason"],
    }
    assert cti.validate_args(schema, {"reason": None}) == []
    missing = cti.validate_args(schema, {})
    assert missing and "reason" in missing[0]


@pytest.mark.asyncio
async def test_dispatch_run_tool_reads_catalog_once(fake_core, monkeypatch):
    probe = _Probe("silence", result={"ok": True, "name": "silence"})
    reads = []
    catalog = ([probe.spec()], {probe.name: probe})

    def once():
        reads.append(1)
        specs, mapping = catalog
        return list(specs), dict(mapping)

    monkeypatch.setattr(cti, "_catalog", once)
    out = await cti.dispatch_run_tool(
        deps=None, name="silence", args={"percent": 1, "reason": "hush"},
        destination="lan",
    )
    assert out.get("ok") is True
    assert probe.calls
    assert len(reads) == 1
