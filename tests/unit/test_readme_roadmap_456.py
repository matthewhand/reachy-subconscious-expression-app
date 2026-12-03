"""#456 — README has a Roadmap TODO section."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
README = REPO / "README.md"


def test_roadmap_todo_section():
    txt = README.read_text()
    assert "## Roadmap TODO" in txt