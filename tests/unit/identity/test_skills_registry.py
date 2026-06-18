"""Contract tests for the markdown-based skill registry.

Skills are markdown files with YAML frontmatter — the standard pattern
from Claude Code / Codex. They are NOT executable code; they're prompts
the LLM reads + follows.
"""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from reachy_subconscious_expression_app.identity.skills_registry import (
    Skill,
    SkillFrontmatter,
    SkillLoadError,
    SkillRegistry,
    parse_skill_file,
)


def _write_skill(root: Path, name: str, *, description: str = "test skill",
                 when_to_use: str = "", body: str = "Hello.") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    p = root / f"{name}.md"
    fm = [f"name: {name}", f"description: {description}"]
    if when_to_use:
        fm.append(f"when_to_use: {when_to_use}")
    p.write_text("---\n" + "\n".join(fm) + "\n---\n" + body)
    return p


# ---- parse_skill_file -----------------------------------------------------


def test_parse_valid_skill(tmp_path):
    p = _write_skill(tmp_path, "foo",
                     description="does foo",
                     when_to_use="when the user mentions foo",
                     body="# do foo\n\nSteps:\n1. step one\n2. step two\n")
    s = parse_skill_file(p)
    assert s.frontmatter.name == "foo"
    assert s.frontmatter.description == "does foo"
    assert s.frontmatter.when_to_use.startswith("when the user")
    assert "step one" in s.body
    # Body is markdown — preserved verbatim
    assert s.body.startswith("# do foo")


def test_missing_file_raises(tmp_path):
    with pytest.raises(SkillLoadError, match="not found"):
        parse_skill_file(tmp_path / "ghost.md")


def test_no_frontmatter_raises(tmp_path):
    p = tmp_path / "bare.md"
    p.write_text("# just markdown with no frontmatter\n")
    with pytest.raises(SkillLoadError, match="missing YAML frontmatter"):
        parse_skill_file(p)


def test_invalid_yaml_raises(tmp_path):
    p = tmp_path / "broken.md"
    p.write_text("---\nname: broken\ndescription: x\n  bad: : :\n---\nbody\n")
    with pytest.raises(SkillLoadError):
        parse_skill_file(p)


def test_frontmatter_must_be_mapping(tmp_path):
    p = tmp_path / "list_fm.md"
    p.write_text("---\n- not\n- a\n- map\n---\nbody\n")
    with pytest.raises(SkillLoadError, match="mapping"):
        parse_skill_file(p)


def test_missing_required_field_name(tmp_path):
    p = tmp_path / "no_name.md"
    p.write_text("---\ndescription: missing name\n---\nbody\n")
    with pytest.raises(SkillLoadError, match="name"):
        parse_skill_file(p)


def test_missing_required_field_description(tmp_path):
    p = tmp_path / "no_desc.md"
    p.write_text("---\nname: no_desc\n---\nbody\n")
    with pytest.raises(SkillLoadError, match="description"):
        parse_skill_file(p)


def test_name_must_match_file_stem(tmp_path):
    p = tmp_path / "real_filename.md"
    p.write_text("---\nname: wrong_name\ndescription: x\n---\nbody\n")
    with pytest.raises(SkillLoadError, match="doesn't match file stem"):
        parse_skill_file(p)


def test_extras_preserved(tmp_path):
    p = tmp_path / "extras.md"
    p.write_text(textwrap.dedent("""\
        ---
        name: extras
        description: x
        custom_field: 42
        another: "hello"
        ---
        body
    """))
    s = parse_skill_file(p)
    assert s.frontmatter.extras == {"custom_field": 42, "another": "hello"}


def test_optional_fields_default(tmp_path):
    p = _write_skill(tmp_path, "minimal")
    s = parse_skill_file(p)
    assert s.frontmatter.when_to_use == ""
    assert s.frontmatter.author == ""
    assert s.frontmatter.version == "0.1.0"


# ---- SkillRegistry --------------------------------------------------------


def test_registry_discovers_md_skills(tmp_path):
    _write_skill(tmp_path, "alpha")
    _write_skill(tmp_path, "beta")
    reg = SkillRegistry(root=tmp_path)
    names = [s.frontmatter.name for s in reg.all()]
    assert "alpha" in names
    assert "beta" in names


def test_registry_ignores_non_markdown(tmp_path):
    _write_skill(tmp_path, "alpha")
    (tmp_path / "ignore.txt").write_text("not a skill")
    (tmp_path / "ignore.json").write_text('{"name": "no"}')
    reg = SkillRegistry(root=tmp_path)
    assert [s.frontmatter.name for s in reg.all()] == ["alpha"]


def test_registry_ignores_dotfiles(tmp_path):
    _write_skill(tmp_path, "alpha")
    _write_skill(tmp_path, ".hidden")
    reg = SkillRegistry(root=tmp_path)
    assert [s.frontmatter.name for s in reg.all()] == ["alpha"]


def test_registry_records_load_errors(tmp_path):
    """Broken skills don't crash the registry — they're listed in errors()."""
    _write_skill(tmp_path, "good")
    (tmp_path / "bad.md").write_text("---\nname: bad\n---\nmissing description\n")
    reg = SkillRegistry(root=tmp_path)
    assert reg.get("good") is not None
    assert "bad.md" in reg.errors()


def test_registry_get_unknown(tmp_path):
    _write_skill(tmp_path, "alpha")
    reg = SkillRegistry(root=tmp_path)
    assert reg.get("missing") is None


def test_registry_reload_picks_up_new_skill(tmp_path):
    _write_skill(tmp_path, "first")
    reg = SkillRegistry(root=tmp_path)
    assert reg.get("second") is None
    _write_skill(tmp_path, "second")
    reg.reload()
    assert reg.get("second") is not None


def test_registry_missing_root_is_safe(tmp_path):
    reg = SkillRegistry(root=tmp_path / "does_not_exist")
    assert reg.all() == []
    assert reg.errors() == {}


# ---- LLM-facing surface ---------------------------------------------------


def test_list_for_llm_returns_name_and_description(tmp_path):
    _write_skill(tmp_path, "alpha", description="does A")
    _write_skill(tmp_path, "beta", description="does B",
                 when_to_use="when the user wants B")
    reg = SkillRegistry(root=tmp_path)
    rows = reg.list_for_llm()
    by_name = {r["name"]: r for r in rows}
    assert by_name["alpha"] == {"name": "alpha", "description": "does A"}
    assert by_name["beta"]["when_to_use"].startswith("when the user")


def test_body_for_llm_returns_full_body(tmp_path):
    _write_skill(tmp_path, "x", body="# Heading\n\nStep 1.\nStep 2.\n")
    reg = SkillRegistry(root=tmp_path)
    body = reg.body_for_llm("x")
    assert body is not None
    assert body.startswith("# Heading")
    assert "Step 2" in body


def test_body_for_llm_unknown_returns_none(tmp_path):
    reg = SkillRegistry(root=tmp_path)
    assert reg.body_for_llm("never_existed") is None


# ---- The bundled examples we ship ----------------------------------------


def test_bundled_announce_milestone_loads():
    from reachy_subconscious_expression_app.identity.skills_registry import DEFAULT_SKILLS_DIR
    reg = SkillRegistry(root=DEFAULT_SKILLS_DIR)
    s = reg.get("announce_milestone")
    assert s is not None
    # The shipping skill should mention the desire_intent tool by name
    assert "desire_intent" in s.body


def test_bundled_handoff_to_persona_loads():
    from reachy_subconscious_expression_app.identity.skills_registry import DEFAULT_SKILLS_DIR
    reg = SkillRegistry(root=DEFAULT_SKILLS_DIR)
    s = reg.get("handoff_to_persona")
    assert s is not None
    # Each of the 8 personas should be referenced by name
    for persona in ("Luna", "Lex", "Nabu", "Mycroft", "Computer",
                    "Casey", "Homie", "Boris"):
        assert persona in s.body
