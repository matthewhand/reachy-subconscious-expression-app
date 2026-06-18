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
EXT_TOOLS = Path(__file__).resolve().parents[3] / "external_tools"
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
    tools_txt = (Path(__file__).resolve().parents[3]
                 / "external_profiles" / "subconscious_expression" / "tools.txt")
    listed = {line.strip() for line in tools_txt.read_text().splitlines()
              if line.strip() and not line.strip().startswith("#")}
    assert "list_skills" in listed
    assert "invoke_skill" in listed


# ---- M14.2: the additional bundled skills --------------------------------

# The skills added in M14.2, with a fragment we expect in each body so the
# tests prove we shipped the real instructions (not an empty stub).
M14_2_SKILLS = {
    "summarise_the_day": "activity diary",
    "explain_your_features": "personas",
    "engage_child_mode": "child",
    "switch_persona_by_context": "handoff_to_persona",
    "describe_current_state": "persona",
}


def test_list_skills_includes_m14_2_skills():
    """Every M14.2 skill shows up in the LLM-visible catalogue alongside the
    two originals."""
    from list_skills import ListSkills
    res = asyncio.run(ListSkills()(_fake_deps()))
    assert res["ok"] is True
    names = {row["name"] for row in res["skills"]}
    # Originals still present...
    assert {"announce_milestone", "handoff_to_persona"} <= names
    # ...and all the new ones.
    assert set(M14_2_SKILLS) <= names
    assert res["count"] == len(res["skills"])


@pytest.mark.parametrize("skill_name", sorted(M14_2_SKILLS))
def test_list_row_has_required_fields(skill_name):
    """Each new skill exposes a valid {name, description, when_to_use} row."""
    from list_skills import ListSkills
    res = asyncio.run(ListSkills()(_fake_deps()))
    row = next(r for r in res["skills"] if r["name"] == skill_name)
    assert row["name"] == skill_name
    assert isinstance(row["description"], str) and row["description"].strip()
    # We authored a when_to_use on every M14.2 skill — it must surface.
    assert row.get("when_to_use", "").strip()


@pytest.mark.parametrize("skill_name,needle", sorted(M14_2_SKILLS.items()))
def test_invoke_each_new_skill_returns_body(skill_name, needle):
    """invoke_skill must return the real markdown body for each new skill."""
    from invoke_skill import InvokeSkill
    res = asyncio.run(InvokeSkill()(_fake_deps(), name=skill_name))
    assert res["ok"] is True
    assert res["name"] == skill_name
    assert isinstance(res["body"], str) and res["body"].strip()
    # Body carries the real instructions, not a placeholder.
    assert needle in res["body"]


def test_new_skills_have_valid_frontmatter_via_registry():
    """Each new skill parses with required + optional frontmatter fields and
    is discoverable by the registry under DEFAULT_SKILLS_DIR."""
    from reachy_subconscious_expression_app.identity.skills_registry import (
        DEFAULT_SKILLS_DIR,
        SkillRegistry,
    )
    reg = SkillRegistry(root=DEFAULT_SKILLS_DIR)
    for name in M14_2_SKILLS:
        s = reg.get(name)
        assert s is not None, f"{name} not discovered by the registry"
        # Required fields.
        assert s.frontmatter.name == name
        assert s.frontmatter.description.strip()
        # File stem must equal the declared name (loader contract).
        assert s.path.stem == name
        # Optional fields we authored on every M14.2 skill.
        assert s.frontmatter.when_to_use.strip()
        assert s.frontmatter.author == "reachy_subconscious_expression_app"
        assert s.frontmatter.version == "0.1.0"


def test_full_registry_loads_cleanly_with_all_bundled_skills():
    """With every bundled skill present, the registry loads with ZERO errors —
    a malformed addition would surface here."""
    from reachy_subconscious_expression_app.identity.skills_registry import (
        DEFAULT_SKILLS_DIR,
        SkillRegistry,
    )
    reg = SkillRegistry(root=DEFAULT_SKILLS_DIR)
    assert reg.errors() == {}
    loaded = {s.frontmatter.name for s in reg.all()}
    # 2 originals + 5 new = the full bundled set is loadable.
    expected = {"announce_milestone", "handoff_to_persona"} | set(M14_2_SKILLS)
    assert expected <= loaded


def test_malformed_skill_rejected_without_breaking_the_others(tmp_path):
    """Drop the real bundled skills next to a deliberately-malformed one:
    the good skills still load, the bad one is recorded in errors() and does
    NOT take the registry down. This guards the contract that a future broken
    skill can never knock out the working ones."""
    from reachy_subconscious_expression_app.identity.skills_registry import (
        DEFAULT_SKILLS_DIR,
        SkillRegistry,
    )
    import shutil

    # Copy the genuine bundled skills into an isolated dir...
    for src in DEFAULT_SKILLS_DIR.glob("*.md"):
        shutil.copy(src, tmp_path / src.name)
    # ...then add a malformed skill (missing the required `description`).
    (tmp_path / "broken_skill.md").write_text(
        "---\nname: broken_skill\n---\nno description, should be rejected\n"
    )

    reg = SkillRegistry(root=tmp_path)
    # The bad one is rejected and logged...
    assert "broken_skill.md" in reg.errors()
    assert reg.get("broken_skill") is None
    # ...but every genuine bundled skill still loaded fine.
    loaded = {s.frontmatter.name for s in reg.all()}
    expected = {"announce_milestone", "handoff_to_persona"} | set(M14_2_SKILLS)
    assert expected <= loaded
