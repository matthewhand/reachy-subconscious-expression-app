"""Contract tests for M60 — conv ``describe_current_expression`` tool.

Since M79 the conv model's body language is driven by the subconscious in a
separate process, so the realtime model can't answer "what are you doing /
feeling?" except by guessing. M60 injects one READ-ONLY tool into conv's
registry for a folded session: ``describe_current_expression``, whose handler
reads the published file-backed contracts (guardian state, motor_state, M66
recency, M27 mood, the transcript categorisation feed) and returns a compact
structured snapshot. ``install_introspection_tool`` /
``remove_introspection_tool`` add/restore exactly the two registry globals,
mirroring M81/M83/M88.

We stub a fake ``core_tools`` module so the tests don't need the conv app,
and redirect every contract file via its REACHY_*_FILE env override so the
default readers hit tmp files (full / partial / missing / corrupt), never the
live /tmp contracts.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
import types

import pytest

from reachy_subconscious_expression_app.core import live_contracts
from reachy_subconscious_expression_app.conscious import conv_introspection_tool
from reachy_subconscious_expression_app.conscious.conv_introspection_tool import (
    INTROSPECTION_TOOL_NAME,
    UNKNOWN,
    DescribeExpressionTool,
)
from reachy_subconscious_expression_app.expression.recency import RecencyStore
from reachy_subconscious_expression_app.subconscious import motor_state


@pytest.fixture
def fake_core(monkeypatch):
    """Install a fake reachy_mini_conversation_app.tools.core_tools module."""
    pkg = types.ModuleType("reachy_mini_conversation_app")
    tools_pkg = types.ModuleType("reachy_mini_conversation_app.tools")
    core = types.ModuleType("reachy_mini_conversation_app.tools.core_tools")
    core.ALL_TOOLS = {"camera": object(), "do_nothing": object()}
    core.ALL_TOOL_SPECS = [{"name": "camera"}, {"name": "do_nothing"}]
    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app", pkg)
    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app.tools", tools_pkg)
    monkeypatch.setitem(
        sys.modules, "reachy_mini_conversation_app.tools.core_tools", core
    )
    return core


@pytest.fixture
def contracts(tmp_path, monkeypatch):
    """Point every contract file the default readers touch at tmp_path."""
    monkeypatch.setenv("REACHY_GUARDIAN_STATE_FILE", str(tmp_path / "guardian.json"))
    monkeypatch.setenv("REACHY_MOTOR_STATE_FILE", str(tmp_path / "motor.json"))
    monkeypatch.setenv("REACHY_TRANSCRIPT_FILE", str(tmp_path / "transcript.jsonl"))
    monkeypatch.setenv("REACHY_RECENCY_FILE", str(tmp_path / "recency.json"))
    monkeypatch.setenv("REACHY_RECENCY_ENABLED", "1")
    return tmp_path


def _tool(**overrides) -> DescribeExpressionTool:
    """Tool with a deterministic mood (its file has no env override) unless
    a test injects its own readers."""
    overrides.setdefault(
        "mood_reader",
        lambda: {"valence": 0.4, "arousal": 0.1, "engagement": 0.7,
                 "top_categories": ["joyful"]},
    )
    return DescribeExpressionTool(**overrides)


def _call(tool: DescribeExpressionTool) -> dict:
    return asyncio.run(tool(None))


# ---- handler: full contracts ----------------------------------------------


def test_full_contracts_round_trip(contracts):
    assert live_contracts.write_guardian_state(
        "SPEAKING", wake_word_armed=False, guard_mode_engaged=True)
    assert motor_state.write_primitive_start(
        "happy_dance", kind="dance", duration_s=30.0, queue_depth=2)
    now = time.time()
    store = RecencyStore()
    store.record("loving1", "emotion", now=now - 120.0)
    store.record("happy_dance", "dance", now=now - 4.0)
    assert live_contracts.append_transcript_event(
        text="let's celebrate!", role="user", intent="celebrate",
        primitives=["happy_dance"], intensity=0.8)

    out = _call(_tool())

    assert out["status"] == "ok"
    assert out["guardian"] == {
        "state": "SPEAKING",
        "wake_word_armed": False,
        "guard_mode_engaged": True,
    }
    body = out["body"]
    assert body["current_primitive"] == "happy_dance"
    assert body["kind"] == "dance"
    assert body["motors_at_rest"] is False
    assert body["queue_depth"] == 2
    # just started a 30 s play — remaining is positive and bounded.
    assert 0.0 < body["remaining_s"] <= 30.0
    assert body["last_completed_ago_s"] is None
    # newest recency fire wins.
    lp = out["last_played"]
    assert lp["name"] == "happy_dance" and lp["kind"] == "dance"
    assert 0.0 <= lp["ago_s"] < 60.0
    assert out["mood"]["valence"] == 0.4
    assert out["mood"]["top_categories"] == ["joyful"]
    cat = out["last_categorisation"]
    assert cat["heard"] == "let's celebrate!"
    assert cat["intent"] == "celebrate"
    assert cat["primitives"] == ["happy_dance"]
    assert cat["intensity"] == 0.8
    assert cat["age_s"] is not None and cat["age_s"] < 60.0


def test_idle_body_reports_no_primitive(contracts):
    motor_state.write_primitive_done(queue_depth=0)
    out = _call(_tool())
    body = out["body"]
    assert body["current_primitive"] is None
    assert body["kind"] is None
    assert body["remaining_s"] is None
    assert body["last_completed_ago_s"] is not None
    assert body["last_completed_ago_s"] < 60.0


# ---- handler: missing / partial / corrupt contracts ------------------------


def test_missing_contracts_degrade_to_unknown(contracts):
    out = _call(_tool(mood_reader=lambda: None))
    assert out["status"] == "ok"
    assert out["guardian"] == UNKNOWN
    assert out["body"] == UNKNOWN
    assert out["last_played"] == UNKNOWN
    assert out["mood"] == UNKNOWN
    assert out["last_categorisation"] == UNKNOWN


def test_partial_guardian_contract_degrades_per_field(contracts, tmp_path):
    # Raw pre-M86-style file: only "state" present.
    (tmp_path / "guardian.json").write_text(json.dumps({"state": "IDLE"}))
    out = _call(_tool())
    g = out["guardian"]
    assert g["state"] == "IDLE"
    assert g["wake_word_armed"] == UNKNOWN
    # read_guardian_state backfills guard_mode_engaged=False (M86 default).
    assert g["guard_mode_engaged"] is False


def test_partial_motor_contract_backfills_schema(contracts, tmp_path):
    (tmp_path / "motor.json").write_text(json.dumps({"current_primitive": "wave"}))
    out = _call(_tool())
    body = out["body"]
    assert body["current_primitive"] == "wave"
    assert body["kind"] is None
    assert body["remaining_s"] is None  # no started_at/duration_s -> no estimate
    assert body["motors_at_rest"] is True  # schema default
    assert body["queue_depth"] == 0


def test_corrupt_contracts_degrade_to_unknown(contracts, tmp_path):
    (tmp_path / "guardian.json").write_text("{not json")
    (tmp_path / "motor.json").write_text("\x00\x01garbage")
    (tmp_path / "recency.json").write_text("[]not json")
    (tmp_path / "transcript.jsonl").write_text("{torn line\nalso bad\n")
    out = _call(_tool(mood_reader=lambda: None))
    assert out["status"] == "ok"
    assert out["guardian"] == UNKNOWN
    assert out["body"] == UNKNOWN
    assert out["last_played"] == UNKNOWN
    assert out["last_categorisation"] == UNKNOWN


# ---- handler: categorisation selection -------------------------------------


def test_categorisation_picks_newest_categorised_event(contracts):
    live_contracts.append_transcript_event(
        text="old", intent="calm", primitives=["breathe"], intensity=0.2)
    live_contracts.append_transcript_event(
        text="new", intent="excited", primitives=["jump"], intensity=0.9)
    # A newer but UNcategorised line (plain chat) must not shadow it.
    live_contracts.append_transcript_event(text="just chatting", role="assistant")
    out = _call(_tool())
    cat = out["last_categorisation"]
    assert cat["heard"] == "new"
    assert cat["intent"] == "excited"


def test_no_categorised_event_yields_unknown(contracts):
    live_contracts.append_transcript_event(text="plain talk", role="user")
    out = _call(_tool())
    assert out["last_categorisation"] == UNKNOWN


# ---- handler: never raises into dispatch ------------------------------------


def _boom():
    raise RuntimeError("contract exploded")


def test_raising_reader_degrades_only_its_block(contracts):
    live_contracts.write_guardian_state("IDLE")
    out = _call(_tool(motor_reader=_boom))
    assert out["status"] == "ok"
    assert out["body"] == UNKNOWN
    assert out["guardian"]["state"] == "IDLE"  # unaffected


def test_all_readers_raising_still_returns_ok(contracts):
    tool = DescribeExpressionTool(
        guardian_reader=_boom, motor_reader=_boom, last_played_reader=_boom,
        mood_reader=_boom, categorisation_reader=_boom)
    out = _call(tool)
    assert out["status"] == "ok"
    assert all(out[k] == UNKNOWN for k in
               ("guardian", "body", "last_played", "mood", "last_categorisation"))


def test_default_mood_reader_shape_or_none():
    """The real mood reader (no env override for its file) must not raise and
    must return either None or a well-formed block."""
    block = conv_introspection_tool._default_mood_reader()
    if block is not None:
        assert set(block) == {"valence", "arousal", "engagement", "top_categories"}
        assert isinstance(block["top_categories"], list)


# ---- spec shape -------------------------------------------------------------


def test_spec_shape_matches_conv_function_spec():
    spec = DescribeExpressionTool().spec()
    assert spec["type"] == "function"
    assert spec["name"] == INTROSPECTION_TOOL_NAME
    assert spec["parameters"]["type"] == "object"
    assert spec["parameters"]["properties"] == {}  # takes no arguments
    assert spec["parameters"]["required"] == []
    json.dumps(spec)  # advertised schema must be JSON-serialisable


def test_result_is_json_serialisable(contracts):
    live_contracts.write_guardian_state("LISTENING")
    motor_state.write_motor_wake(queue_depth=1)
    json.dumps(_call(_tool()))  # realtime function output must serialise


# ---- install / remove --------------------------------------------------------


def test_install_adds_tool_to_both_globals(fake_core):
    token = conv_introspection_tool.install_introspection_tool()
    assert token is not None
    assert INTROSPECTION_TOOL_NAME in fake_core.ALL_TOOLS
    spec_names = {s["name"] for s in fake_core.ALL_TOOL_SPECS}
    assert INTROSPECTION_TOOL_NAME in spec_names
    # pre-existing tools untouched
    assert "camera" in fake_core.ALL_TOOLS
    assert "do_nothing" in fake_core.ALL_TOOLS


def test_remove_restores_both_globals(fake_core):
    original_tools = dict(fake_core.ALL_TOOLS)
    original_specs = list(fake_core.ALL_TOOL_SPECS)
    token = conv_introspection_tool.install_introspection_tool()
    conv_introspection_tool.remove_introspection_tool(token)
    assert fake_core.ALL_TOOLS == original_tools
    assert fake_core.ALL_TOOL_SPECS == original_specs


def test_install_does_not_duplicate_spec_on_double_install(fake_core):
    t1 = conv_introspection_tool.install_introspection_tool()
    conv_introspection_tool.install_introspection_tool()  # second over the first
    names = [s["name"] for s in fake_core.ALL_TOOL_SPECS]
    assert names.count(INTROSPECTION_TOOL_NAME) == 1
    # restoring the first token yields the original registry (no tool).
    conv_introspection_tool.remove_introspection_tool(t1)
    assert INTROSPECTION_TOOL_NAME not in fake_core.ALL_TOOLS


def test_install_returns_none_when_conv_absent(monkeypatch):
    monkeypatch.setitem(
        sys.modules, "reachy_mini_conversation_app.tools.core_tools", None
    )
    assert conv_introspection_tool.install_introspection_tool() is None


def test_remove_with_none_token_leaves_registry_untouched(fake_core):
    """remove(None) — nothing was installed — is a clean no-op: it must not
    raise AND must not mutate the existing tool registry."""
    before = dict(fake_core.ALL_TOOLS)
    conv_introspection_tool.remove_introspection_tool(None)
    assert fake_core.ALL_TOOLS == before


def test_installed_tool_is_dispatchable(fake_core, contracts):
    """The instance placed in ALL_TOOLS is awaitable like conv expects."""
    live_contracts.write_guardian_state("THINKING")
    tool = _tool()
    conv_introspection_tool.install_introspection_tool(tool)
    looked_up = fake_core.ALL_TOOLS[INTROSPECTION_TOOL_NAME]
    out = asyncio.run(looked_up(None))
    assert out["status"] == "ok"
    assert out["guardian"]["state"] == "THINKING"
