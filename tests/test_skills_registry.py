"""M14 — contract tests for the filesystem skill registry."""

from __future__ import annotations

import json
import textwrap
from pathlib import Path

import pytest

from reachy_subconscious_expression_app.skills_registry import (
    Skill,
    SkillLoadError,
    SkillManifest,
    SkillRegistry,
    load_skill,
)


def _write_skill(root: Path, name: str, *, manifest: dict | None = None,
                 entry_code: str | None = None) -> Path:
    folder = root / name
    folder.mkdir(parents=True, exist_ok=True)
    mf = manifest or {
        "name": name,
        "description": f"test skill {name}",
        "parameters_schema": {"type": "object", "properties": {}},
        "entry": "skill.py",
    }
    (folder / "manifest.json").write_text(json.dumps(mf))
    (folder / "skill.py").write_text(
        entry_code or "def run(**kwargs):\n    return {'ok': True, 'echo': kwargs}\n"
    )
    return folder


# ---- load_skill -----------------------------------------------------------


def test_load_valid_skill(tmp_path):
    folder = _write_skill(tmp_path, "foo")
    s = load_skill(folder)
    assert s.manifest.name == "foo"
    assert s.manifest.description.startswith("test skill")
    assert callable(s.run)
    assert s.run(x=1) == {"ok": True, "echo": {"x": 1}}


def test_missing_manifest_raises(tmp_path):
    folder = tmp_path / "no_manifest"
    folder.mkdir()
    (folder / "skill.py").write_text("def run(): pass")
    with pytest.raises(SkillLoadError, match="no manifest"):
        load_skill(folder)


def test_invalid_json_manifest_raises(tmp_path):
    folder = tmp_path / "bad_json"
    folder.mkdir()
    (folder / "manifest.json").write_text("{not json")
    (folder / "skill.py").write_text("def run(): return {}")
    with pytest.raises(SkillLoadError, match="not valid JSON"):
        load_skill(folder)


def test_manifest_name_must_match_folder(tmp_path):
    folder = _write_skill(tmp_path, "real_name",
                          manifest={"name": "different",
                                    "description": "x",
                                    "parameters_schema": {"type": "object"},
                                    "entry": "skill.py"})
    with pytest.raises(SkillLoadError, match="doesn't match folder"):
        load_skill(folder)


def test_missing_run_function_raises(tmp_path):
    folder = _write_skill(tmp_path, "no_run",
                          entry_code="# no run defined here\nx = 1\n")
    with pytest.raises(SkillLoadError, match="must define"):
        load_skill(folder)


def test_missing_required_field_raises(tmp_path):
    folder = tmp_path / "missing_desc"
    folder.mkdir()
    (folder / "manifest.json").write_text(json.dumps({
        "name": "missing_desc",
        # no description
        "parameters_schema": {"type": "object"},
    }))
    (folder / "skill.py").write_text("def run(): return {}")
    with pytest.raises(SkillLoadError, match="description"):
        load_skill(folder)


def test_parameters_schema_must_be_object(tmp_path):
    folder = tmp_path / "bad_schema"
    folder.mkdir()
    (folder / "manifest.json").write_text(json.dumps({
        "name": "bad_schema",
        "description": "x",
        "parameters_schema": "not a dict",
    }))
    (folder / "skill.py").write_text("def run(): return {}")
    with pytest.raises(SkillLoadError, match="parameters_schema"):
        load_skill(folder)


def test_custom_entry_filename(tmp_path):
    folder = tmp_path / "custom_entry"
    folder.mkdir()
    (folder / "manifest.json").write_text(json.dumps({
        "name": "custom_entry",
        "description": "x",
        "parameters_schema": {"type": "object"},
        "entry": "main.py",
    }))
    (folder / "main.py").write_text("def run(**kw): return {'ok': True, 'via': 'main'}")
    s = load_skill(folder)
    assert s.run()["via"] == "main"


# ---- SkillRegistry --------------------------------------------------------


def test_registry_discovers_skills(tmp_path):
    _write_skill(tmp_path, "alpha")
    _write_skill(tmp_path, "beta")
    reg = SkillRegistry(root=tmp_path)
    names = [s.manifest.name for s in reg.all()]
    assert "alpha" in names
    assert "beta" in names


def test_registry_skips_hidden_dirs(tmp_path):
    _write_skill(tmp_path, "alpha")
    _write_skill(tmp_path, ".hidden")
    _write_skill(tmp_path, "__pycache__")
    reg = SkillRegistry(root=tmp_path)
    names = [s.manifest.name for s in reg.all()]
    assert names == ["alpha"]


def test_registry_records_load_errors(tmp_path):
    """Broken skills don't crash the registry — they're recorded in errors()."""
    _write_skill(tmp_path, "good")
    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "manifest.json").write_text("{not json")
    reg = SkillRegistry(root=tmp_path)
    assert reg.get("good") is not None
    assert "bad" in reg.errors()


def test_registry_get_unknown(tmp_path):
    _write_skill(tmp_path, "alpha")
    reg = SkillRegistry(root=tmp_path)
    assert reg.get("missing") is None


def test_registry_call_dispatches(tmp_path):
    _write_skill(tmp_path, "echo")
    reg = SkillRegistry(root=tmp_path)
    assert reg.call("echo", x=1)["echo"] == {"x": 1}


def test_registry_call_unknown_skill(tmp_path):
    reg = SkillRegistry(root=tmp_path)
    out = reg.call("notreal")
    assert out["ok"] is False
    assert "unknown skill" in out["error"]


def test_registry_call_wraps_exceptions(tmp_path):
    _write_skill(tmp_path, "boom",
                 entry_code="def run(**kw): raise RuntimeError('oh no')")
    reg = SkillRegistry(root=tmp_path)
    out = reg.call("boom")
    assert out["ok"] is False
    assert "RuntimeError" in out["error"]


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


# ---- the bundled current_time example ------------------------------------


def test_bundled_current_time_skill_loads():
    """The example skill we ship must always load + work."""
    from reachy_subconscious_expression_app.skills_registry import DEFAULT_SKILLS_DIR
    reg = SkillRegistry(root=DEFAULT_SKILLS_DIR)
    skill = reg.get("current_time")
    assert skill is not None
    result = skill.run()
    assert result["ok"] is True
    assert ":" in result["iso"]


def test_bundled_current_time_with_tz():
    from reachy_subconscious_expression_app.skills_registry import DEFAULT_SKILLS_DIR
    reg = SkillRegistry(root=DEFAULT_SKILLS_DIR)
    result = reg.call("current_time", tz="Europe/London")
    assert result["ok"] is True
    assert "London" in result["timezone"] or "BST" in result["timezone"] or "GMT" in result["timezone"]


def test_bundled_current_time_with_bad_tz():
    from reachy_subconscious_expression_app.skills_registry import DEFAULT_SKILLS_DIR
    reg = SkillRegistry(root=DEFAULT_SKILLS_DIR)
    result = reg.call("current_time", tz="Not/A/Zone")
    assert result["ok"] is False
    assert "hint" in result
