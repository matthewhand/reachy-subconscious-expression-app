"""M14 — Filesystem-based skill registry.

Each skill is a folder under `skills/<name>/` containing:
  - manifest.json    — declares name, description, parameters_schema, entry
  - <entry>.py       — the implementation: defines `run(**kwargs) -> dict`

The loader scans the skills dir at startup, validates manifests against
SkillManifest, and exposes them as callable Skills. M15 will add sandboxing
(Docker / restricted env); for now skills run in-process.

Skills are intentionally simple: no side-effect framework, no streaming, no
async — they're synchronous functions returning a dict. The LLM-tool wrapper
turns each into a conv-app Tool with name = skill name.
"""

from __future__ import annotations

import importlib.util
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable


log = logging.getLogger("skills")


DEFAULT_SKILLS_DIR = Path(__file__).resolve().parent / "skills"


@dataclass(frozen=True)
class SkillManifest:
    name: str
    description: str
    parameters_schema: dict
    entry: str = "skill.py"   # filename in the skill dir, relative
    author: str = ""
    version: str = "0.1.0"


@dataclass
class Skill:
    manifest: SkillManifest
    folder: Path
    run: Callable[..., dict]


class SkillLoadError(ValueError):
    pass


def _load_manifest(folder: Path) -> SkillManifest:
    mf = folder / "manifest.json"
    if not mf.exists():
        raise SkillLoadError(f"no manifest.json in {folder}")
    try:
        data = json.loads(mf.read_text())
    except json.JSONDecodeError as e:
        raise SkillLoadError(f"manifest.json in {folder} is not valid JSON: {e}") from e
    for required in ("name", "description", "parameters_schema"):
        if required not in data:
            raise SkillLoadError(f"manifest in {folder} missing required field {required!r}")
    if not isinstance(data["parameters_schema"], dict):
        raise SkillLoadError(f"parameters_schema in {folder} must be a JSON object")
    return SkillManifest(
        name=str(data["name"]),
        description=str(data["description"]),
        parameters_schema=dict(data["parameters_schema"]),
        entry=str(data.get("entry") or "skill.py"),
        author=str(data.get("author") or ""),
        version=str(data.get("version") or "0.1.0"),
    )


def _load_entry(folder: Path, entry: str) -> Callable[..., dict]:
    entry_path = folder / entry
    if not entry_path.exists():
        raise SkillLoadError(f"entry {entry!r} not found in {folder}")
    spec = importlib.util.spec_from_file_location(
        f"reachy_skill_{folder.name}", entry_path,
    )
    if spec is None or spec.loader is None:
        raise SkillLoadError(f"cannot import {entry_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    run = getattr(module, "run", None)
    if not callable(run):
        raise SkillLoadError(f"{entry_path} must define a top-level `run(**kwargs) -> dict`")
    return run


def load_skill(folder: Path) -> Skill:
    """Load + validate a single skill folder."""
    manifest = _load_manifest(folder)
    if manifest.name != folder.name:
        raise SkillLoadError(
            f"manifest name {manifest.name!r} doesn't match folder {folder.name!r}"
        )
    run = _load_entry(folder, manifest.entry)
    return Skill(manifest=manifest, folder=folder, run=run)


@dataclass
class SkillRegistry:
    """Discovers skills under a root dir; provides lookup + list."""

    root: Path = field(default_factory=lambda: DEFAULT_SKILLS_DIR)
    _skills: dict[str, Skill] = field(default_factory=dict, init=False)
    _errors: dict[str, str] = field(default_factory=dict, init=False)

    def __post_init__(self) -> None:
        self.reload()

    def reload(self) -> None:
        self._skills.clear()
        self._errors.clear()
        if not self.root.exists():
            return
        for child in sorted(self.root.iterdir()):
            if not child.is_dir():
                continue
            if child.name.startswith(".") or child.name.startswith("__"):
                continue
            try:
                skill = load_skill(child)
            except SkillLoadError as e:
                self._errors[child.name] = str(e)
                log.warning("skill %s failed to load: %s", child.name, e)
                continue
            self._skills[skill.manifest.name] = skill

    def all(self) -> list[Skill]:
        return list(self._skills.values())

    def get(self, name: str) -> Skill | None:
        return self._skills.get(name)

    def errors(self) -> dict[str, str]:
        return dict(self._errors)

    def call(self, name: str, **kwargs: Any) -> dict:
        """Invoke a skill by name. Returns the dict it returns; wraps any
        exception into {ok: False, error: ...}."""
        skill = self.get(name)
        if skill is None:
            return {"ok": False, "error": f"unknown skill {name!r}"}
        try:
            return skill.run(**kwargs)
        except Exception as e:
            log.exception("skill %s raised", name)
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}
