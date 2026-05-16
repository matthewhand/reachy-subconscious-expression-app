"""M14.1 — contract tests for the list_skills + invoke_skill tools.

These wire the markdown-based SkillRegistry into the conv-app tool
surface. The tools are pure read-only shims:
  - `list_skills`  → SkillRegistry().list_for_llm()
  - `invoke_skill(name)` → SkillRegistry().body_for_llm(name) or hint
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

# external_tools is a flat directory; add it to the path so we can import
# each tool by its file stem (the same way the conv app's loader does).
EXT_TOOLS = Path(__file__).resolve().parent.parent / "external_tools"
sys.path.insert(0, str(EXT_TOOLS))


def _fake_deps():
    deps = MagicMock()
    deps.reachy_mini = MagicMock()
    deps.movement_manager = MagicMock()
    return deps


# ---- import / surface -----------------------------------------------------


def test_list_skills_importable_from_external_tools():
    """The tool module must be importable by the conv-app loader (by file stem)."""
    import list_skills as mod
    assert hasattr(mod, "ListSkills")


def test_invoke_skill_importable_from_external_tools():
    import invoke_skill as mod
    assert hasattr(mod, "InvokeSkill")


def test_tool_metadata_list_skills():
    from list_skills import ListSkills
    t = ListSkills()
    assert t.name == "list_skills"
    assert t.description and isinstance(t.description, str)
    assert t.parameters_schema["type"] == "object"
    # No required params
    assert t.parameters_schema.get("required", []) == []


def test_tool_metadata_invoke_skill():
    from invoke_skill import InvokeSkill
    t = InvokeSkill()
    assert t.name == "invoke_skill"
    assert t.description and isinstance(t.description, str)
    schema = t.parameters_schema
    assert schema["type"] == "object"
    assert "name" in schema["properties"]
    assert schema["properties"]["name"]["type"] == "string"
    assert schema["required"] == ["name"]


# ---- list_skills behaviour ------------------------------------------------


def test_list_skills_returns_bundled_examples():
    """The two skills we ship (announce_milestone + handoff_to_persona) must
    show up in the LLM-visible list."""
    from list_skills import ListSkills
    res = asyncio.run(ListSkills()(_fake_deps()))
    assert res["ok"] is True
    names = [row["name"] for row in res["skills"]]
    assert "announce_milestone" in names
    assert "handoff_to_persona" in names
    # And each row has the required fields
    for row in res["skills"]:
        assert "name" in row and "description" in row
    assert res["count"] == len(res["skills"])


# ---- invoke_skill behaviour -----------------------------------------------


def test_invoke_skill_known_returns_body():
    from invoke_skill import InvokeSkill
    res = asyncio.run(InvokeSkill()(_fake_deps(), name="announce_milestone"))
    assert res["ok"] is True
    assert res["name"] == "announce_milestone"
    assert isinstance(res["body"], str) and res["body"].strip()
    # The bundled skill is documented to reference desire_intent by name
    assert "desire_intent" in res["body"]


def test_invoke_skill_unknown_returns_hint():
    from invoke_skill import InvokeSkill
    res = asyncio.run(InvokeSkill()(_fake_deps(), name="does_not_exist_xyz"))
    assert res["ok"] is False
    assert "error" in res
    # Hint list includes the real skills so the LLM can recover
    assert "available" in res
    assert "announce_milestone" in res["available"]


def test_invoke_skill_empty_name_returns_error():
    from invoke_skill import InvokeSkill
    res = asyncio.run(InvokeSkill()(_fake_deps(), name=""))
    assert res["ok"] is False
    assert "error" in res


def test_invoke_skill_handoff_to_persona_body():
    """The other bundled skill should also be invokable."""
    from invoke_skill import InvokeSkill
    res = asyncio.run(InvokeSkill()(_fake_deps(), name="handoff_to_persona"))
    assert res["ok"] is True
    assert "Luna" in res["body"]


# ---- profile wiring -------------------------------------------------------


def test_tools_txt_lists_both_tools():
    """tools.txt drives the conv-app loader — both new tools must be listed
    or they won't be visible to the LLM."""
    tools_txt = (Path(__file__).resolve().parent.parent
                 / "external_profiles" / "subconscious_expression" / "tools.txt")
    listed = {line.strip() for line in tools_txt.read_text().splitlines()
              if line.strip() and not line.strip().startswith("#")}
    assert "list_skills" in listed
    assert "invoke_skill" in listed
