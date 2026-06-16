"""Filesystem-based markdown skill registry — Claude-Code style.

Each skill is a single markdown file under `skills/` with YAML frontmatter:

    ---
    name: my_skill
    description: One-line summary the LLM sees in the skill list.
    when_to_use: Optional — short note on when the LLM should pick this.
    ---

    # My skill

    The body is instructions for the LLM — written for an LLM to read +
    follow. Reference tools by name, include checklists, examples, etc.
    The LLM reads this verbatim and acts on it.

The LLM sees:
  - `list_skills()`           → name + description for every skill
  - `invoke_skill(name)`      → returns the full markdown body so the LLM
                                 can read + follow it inline

Skills do NOT execute code on our side. They are prompts the LLM
mentally executes. If you need code execution, that's a Tool (separate
concept, lives in `external_tools/`).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


log = logging.getLogger("skills")


DEFAULT_SKILLS_DIR = Path(__file__).resolve().parent.parent / "skills"

# `---\n...\n---\n` at the start of the file
FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n(.*)\Z", re.S)


@dataclass(frozen=True)
class SkillFrontmatter:
    name: str
    description: str
    when_to_use: str = ""
    author: str = ""
    version: str = "0.1.0"
    # Extra fields preserved so non-standard frontmatter doesn't get lost
    extras: dict = field(default_factory=dict)


@dataclass
class Skill:
    """A markdown skill the LLM can list + invoke."""
    frontmatter: SkillFrontmatter
    body: str            # markdown content after the frontmatter
    path: Path           # file path (for debugging)

    @property
    def full_markdown(self) -> str:
        """Reconstruct the full markdown (frontmatter + body)."""
        fm_lines = [f"name: {self.frontmatter.name}",
                    f"description: {self.frontmatter.description}"]
        if self.frontmatter.when_to_use:
            fm_lines.append(f"when_to_use: {self.frontmatter.when_to_use}")
        if self.frontmatter.author:
            fm_lines.append(f"author: {self.frontmatter.author}")
        if self.frontmatter.version:
            fm_lines.append(f"version: {self.frontmatter.version}")
        return "---\n" + "\n".join(fm_lines) + "\n---\n" + self.body


class SkillLoadError(ValueError):
    pass


def parse_skill_file(path: Path) -> Skill:
    """Parse one markdown skill file. Raises SkillLoadError on bad frontmatter."""
    if not path.exists():
        raise SkillLoadError(f"skill file not found: {path}")
    text = path.read_text()
    m = FRONTMATTER_RE.match(text)
    if not m:
        raise SkillLoadError(
            f"{path.name} missing YAML frontmatter; expected --- ... --- at top"
        )
    fm_yaml, body = m.group(1), m.group(2)
    try:
        fm_dict = yaml.safe_load(fm_yaml) or {}
    except yaml.YAMLError as e:
        raise SkillLoadError(f"{path.name} frontmatter isn't valid YAML: {e}") from e
    if not isinstance(fm_dict, dict):
        raise SkillLoadError(f"{path.name} frontmatter must be a YAML mapping")
    for required in ("name", "description"):
        if not fm_dict.get(required):
            raise SkillLoadError(f"{path.name} frontmatter missing required {required!r}")
    # File stem must match the declared name (mirrors Claude Code's convention)
    if fm_dict["name"] != path.stem:
        raise SkillLoadError(
            f"{path.name}: frontmatter name {fm_dict['name']!r} doesn't match file stem {path.stem!r}"
        )
    known = {"name", "description", "when_to_use", "author", "version"}
    fm = SkillFrontmatter(
        name=str(fm_dict["name"]),
        description=str(fm_dict["description"]),
        when_to_use=str(fm_dict.get("when_to_use") or ""),
        author=str(fm_dict.get("author") or ""),
        version=str(fm_dict.get("version") or "0.1.0"),
        extras={k: v for k, v in fm_dict.items() if k not in known},
    )
    return Skill(frontmatter=fm, body=body.lstrip("\n"), path=path)


@dataclass
class SkillRegistry:
    """Scans `<root>/*.md` for skills. Records load errors per file."""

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
        for f in sorted(self.root.iterdir()):
            if not f.is_file() or f.suffix.lower() != ".md":
                continue
            if f.name.startswith("."):
                continue
            try:
                s = parse_skill_file(f)
            except SkillLoadError as e:
                self._errors[f.name] = str(e)
                log.warning("skill %s failed to load: %s", f.name, e)
                continue
            self._skills[s.frontmatter.name] = s

    def all(self) -> list[Skill]:
        return list(self._skills.values())

    def get(self, name: str) -> Skill | None:
        return self._skills.get(name)

    def errors(self) -> dict[str, str]:
        return dict(self._errors)

    # ---- LLM-facing surface --------------------------------------------

    def list_for_llm(self) -> list[dict]:
        """Compact list the LLM sees via the `list_skills` tool —
        name + description + (when_to_use if set)."""
        out: list[dict] = []
        for s in self._skills.values():
            row = {
                "name": s.frontmatter.name,
                "description": s.frontmatter.description,
            }
            if s.frontmatter.when_to_use:
                row["when_to_use"] = s.frontmatter.when_to_use
            out.append(row)
        return out

    def body_for_llm(self, name: str) -> str | None:
        """The `invoke_skill` tool returns this — the full markdown body
        for the LLM to read + follow."""
        s = self.get(name)
        return s.body if s else None
