"""Contract tests for M43 — give the (default persona) conv model a
``query_user_guide`` tool that searches the robot's USER_GUIDE on-device.

The realtime conv model knows nothing about *this* robot's features. M43 adds
one tool — ``query_user_guide`` — whose handler runs an in-memory BM25 search
(the entity_search Haystack pattern) over the guide's sections and returns the
best match for the model to relay. ``install_guide_tool`` / ``remove_guide_tool``
add/restore exactly the two conv registry globals, mirroring the sleep/agent/
introspection seam tools, and are gated to the default persona.

We stub a fake ``core_tools`` module so install/remove tests don't need the conv
app, and drive search against a small fixture guide so nothing reads the real
docs-repo file.
"""

from __future__ import annotations

import asyncio
import sys
import types

import pytest

from reachy_subconscious_expression_app.conscious import conv_guide_tool
from reachy_subconscious_expression_app.conscious.conv_guide_tool import (
    GUIDE_TOOL_NAME,
    GuideIndex,
    QueryUserGuideTool,
    split_into_sections,
)


# A tiny stand-in guide with the same heading structure as the real one, so a
# known question ("how do I turn on guard mode?") has an unambiguous best match.
FIXTURE_GUIDE = """\
# Reachy User Guide

Intro preamble that has no heading of its own.

## At a glance

Reachy runs three threads: conscious, subconscious, guardian. It listens via
the mic, runs the realtime LLM, speaks responses, and animates itself.

## Guard mode

To turn on guard mode, say "Alexa" — it toggles the watchful patrol on and off.
Guard mode pans the room, captures frames, and announces intruders. You can
also enable guard on boot from the Guard tab for vacation coverage.

## Changing the voice

Pick the TTS engine and voice in the Settings area. Each persona has its own
voice; you can preview voices before selecting one.

## Notifications

Wire Home Assistant notifications by setting the webhook in the Settings area,
then choose quiet mode hours so the robot stays silent overnight.
"""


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
def guide_file(tmp_path, monkeypatch):
    """Write the fixture guide and point REACHY_USER_GUIDE_PATH at it."""
    path = tmp_path / "USER_GUIDE.md"
    path.write_text(FIXTURE_GUIDE, encoding="utf-8")
    monkeypatch.setenv("REACHY_USER_GUIDE_PATH", str(path))
    return path


@pytest.fixture
def built_index(guide_file):
    """A GuideIndex built from the fixture guide."""
    idx = GuideIndex()
    assert idx.ensure_built() is True
    return idx


# ---- section splitting (pure) --------------------------------------------


def test_split_into_sections_uses_headings():
    secs = split_into_sections(FIXTURE_GUIDE)
    titles = [s["title"] for s in secs]
    assert "Guard mode" in titles
    assert "Changing the voice" in titles
    # The pre-heading preamble has no title and is dropped.
    assert all(t for t in titles)


def test_split_section_body_includes_heading_and_prose():
    secs = split_into_sections(FIXTURE_GUIDE)
    guard = next(s for s in secs if s["title"] == "Guard mode")
    assert guard["body"].startswith("## Guard mode")
    assert "Alexa" in guard["body"]


def test_split_empty_text_yields_nothing():
    assert split_into_sections("") == []
    assert split_into_sections("no headings here, just text") == []


# ---- index build + search ------------------------------------------------


def test_index_builds_once_and_is_not_rebuilt_when_unchanged(built_index, monkeypatch):
    """ensure_built() is idempotent: a second call on an unchanged file does
    not rebuild (the index built once is reused)."""
    calls = {"n": 0}
    real_build = built_index._build_from_text

    def counting_build(text):
        calls["n"] += 1
        return real_build(text)

    monkeypatch.setattr(built_index, "_build_from_text", counting_build)
    # Already built by the fixture; these must not trigger another build.
    assert built_index.ensure_built() is True
    assert built_index.ensure_built() is True
    assert calls["n"] == 0
    assert built_index.section_count >= 4


def test_index_rebuilds_when_file_changes(guide_file):
    idx = GuideIndex()
    assert idx.ensure_built() is True
    first = idx.section_count
    # Append a new section + bump mtime so the staleness check fires.
    guide_file.write_text(
        FIXTURE_GUIDE + "\n## Brand new section\n\nFresh content.\n",
        encoding="utf-8",
    )
    import os
    os.utime(guide_file, (10_000_000_000, 10_000_000_000))
    assert idx.ensure_built() is True
    assert idx.section_count == first + 1


def test_search_returns_relevant_section_for_known_question(built_index):
    hits = built_index.search("how do I turn on guard mode?")
    assert hits
    assert hits[0]["title"] == "Guard mode"
    assert "Alexa" in hits[0]["text"]


def test_index_skips_table_of_contents_scaffold(tmp_path, monkeypatch):
    """A table-of-contents section is excluded from the index (it's a pure
    link list that crowds out real content), while split_into_sections (the
    structural splitter) still reports it."""
    guide = (
        "# Title\n\n## Table of contents\n\n- guard mode\n- voices\n\n"
        "## Guard mode\n\nSay Alexa to toggle guard mode.\n"
    )
    path = tmp_path / "g.md"
    path.write_text(guide, encoding="utf-8")
    monkeypatch.setenv("REACHY_USER_GUIDE_PATH", str(path))
    # The pure splitter sees the TOC heading ...
    assert any(s["title"] == "Table of contents"
               for s in split_into_sections(guide))
    # ... but the built index does not index it.
    idx = GuideIndex()
    assert idx.ensure_built() is True
    indexed = {s["title"] for s in idx._sections}
    assert "Table of contents" not in indexed
    assert "Guard mode" in indexed


def test_search_voice_question_finds_voice_section(built_index):
    hits = built_index.search("how do I change your voice?")
    assert hits
    assert hits[0]["title"] == "Changing the voice"


def test_search_top_k_caps_results(built_index):
    hits = built_index.search("guard mode voice notifications", top_k=2)
    assert len(hits) <= 2


def test_search_empty_question_returns_empty(built_index):
    assert built_index.search("") == []


def test_search_before_build_when_guide_missing(tmp_path, monkeypatch):
    """A missing guide file leaves the index unbuilt and search empty."""
    monkeypatch.setenv("REACHY_USER_GUIDE_PATH", str(tmp_path / "nope.md"))
    idx = GuideIndex()
    assert idx.available() is False
    assert idx.search("anything") == []


# ---- tool behaviour ------------------------------------------------------


def test_tool_returns_sections_for_known_question(built_index):
    tool = QueryUserGuideTool(index=built_index)
    out = asyncio.run(tool(None, question="how do I turn on guard mode?"))
    assert out["status"] == "ok"
    assert out["sections"]
    assert out["sections"][0]["title"] == "Guard mode"


def test_tool_degrades_when_guide_unavailable(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_USER_GUIDE_PATH", str(tmp_path / "absent.md"))
    tool = QueryUserGuideTool(index=GuideIndex())
    out = asyncio.run(tool(None, question="what can you do?"))
    assert out["status"] == "unavailable"
    assert "detail" in out


def test_tool_errors_on_empty_question(built_index):
    tool = QueryUserGuideTool(index=built_index)
    out = asyncio.run(tool(None, question=""))
    assert out["status"] == "error"


def test_tool_reports_no_match_when_search_empty(monkeypatch, built_index):
    """An available guide that yields no hits reports no_match, never raises."""
    monkeypatch.setattr(built_index, "search", lambda q, top_k=3: [])
    tool = QueryUserGuideTool(index=built_index)
    out = asyncio.run(tool(None, question="quantum chromodynamics"))
    assert out["status"] == "no_match"


def test_tool_never_raises_when_index_raises(monkeypatch):
    """A reader/search blowup degrades to status=error, never propagates."""
    class Boom(GuideIndex):
        def available(self):  # noqa: D401
            raise RuntimeError("kaboom")

    tool = QueryUserGuideTool(index=Boom())
    out = asyncio.run(tool(None, question="x"))
    assert out["status"] == "error"


def test_spec_shape_matches_conv_function_spec():
    spec = QueryUserGuideTool().spec()
    assert spec["type"] == "function"
    assert spec["name"] == GUIDE_TOOL_NAME
    assert "parameters" in spec and spec["parameters"]["type"] == "object"
    assert "question" in spec["parameters"]["properties"]
    assert spec["parameters"]["required"] == ["question"]


# ---- install / remove (default persona, via autouse persona isolation) ----
#
# The autouse _isolate_persona_file fixture points the current-persona file at
# an empty tmp path, so current_persona() == default (Nabu) and the gate is ON.


def test_install_adds_tool_to_both_globals(fake_core):
    token = conv_guide_tool.install_guide_tool()
    assert token is not None
    assert GUIDE_TOOL_NAME in fake_core.ALL_TOOLS
    spec_names = {s["name"] for s in fake_core.ALL_TOOL_SPECS}
    assert GUIDE_TOOL_NAME in spec_names
    # pre-existing tools untouched
    assert "camera" in fake_core.ALL_TOOLS
    assert "do_nothing" in fake_core.ALL_TOOLS


def test_remove_restores_both_globals(fake_core):
    original_tools = dict(fake_core.ALL_TOOLS)
    original_specs = list(fake_core.ALL_TOOL_SPECS)
    token = conv_guide_tool.install_guide_tool()
    conv_guide_tool.remove_guide_tool(token)
    assert fake_core.ALL_TOOLS == original_tools
    assert fake_core.ALL_TOOL_SPECS == original_specs


def test_install_does_not_duplicate_spec_on_double_install(fake_core):
    t1 = conv_guide_tool.install_guide_tool()
    conv_guide_tool.install_guide_tool()  # second install over the first
    names = [s["name"] for s in fake_core.ALL_TOOL_SPECS]
    assert names.count(GUIDE_TOOL_NAME) == 1
    conv_guide_tool.remove_guide_tool(t1)
    assert GUIDE_TOOL_NAME not in fake_core.ALL_TOOLS


def test_install_returns_none_when_conv_absent(monkeypatch):
    monkeypatch.setitem(
        sys.modules, "reachy_mini_conversation_app.tools.core_tools", None
    )
    assert conv_guide_tool.install_guide_tool() is None


def test_remove_with_none_token_leaves_registry_untouched(fake_core):
    """remove(None) — nothing was installed — is a clean no-op: it must not
    raise AND must not mutate the existing tool registry."""
    before = dict(fake_core.ALL_TOOLS)
    conv_guide_tool.remove_guide_tool(None)
    assert fake_core.ALL_TOOLS == before


def test_installed_tool_is_dispatchable(fake_core, built_index):
    """The instance placed in ALL_TOOLS is awaitable like conv expects."""
    tool = QueryUserGuideTool(index=built_index)
    conv_guide_tool.install_guide_tool(tool)
    looked_up = fake_core.ALL_TOOLS[GUIDE_TOOL_NAME]
    out = asyncio.run(looked_up(None, question="how do I turn on guard mode?"))
    assert out["status"] == "ok"
    assert out["sections"][0]["title"] == "Guard mode"


# ---- persona gating ------------------------------------------------------


def test_install_skipped_for_non_default_persona(fake_core, monkeypatch):
    """Themed personas don't get the concierge tool."""
    from reachy_subconscious_expression_app.identity import personas
    personas.set_current_persona("Lex")
    token = conv_guide_tool.install_guide_tool()
    assert token is None
    assert GUIDE_TOOL_NAME not in fake_core.ALL_TOOLS


def test_install_for_non_default_when_override_set(fake_core, monkeypatch):
    """REACHY_GUIDE_TOOL_ALL_PERSONAS forces the tool on for any persona."""
    from reachy_subconscious_expression_app.identity import personas
    personas.set_current_persona("Lex")
    monkeypatch.setenv("REACHY_GUIDE_TOOL_ALL_PERSONAS", "1")
    token = conv_guide_tool.install_guide_tool()
    assert token is not None
    assert GUIDE_TOOL_NAME in fake_core.ALL_TOOLS


def test_gate_true_for_default_persona():
    assert conv_guide_tool._gate_to_default_persona() is True
