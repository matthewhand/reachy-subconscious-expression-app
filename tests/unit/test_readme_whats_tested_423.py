"""#423 — README has a What's tested section."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
README = REPO / "README.md"


def test_whats_tested_section():
    txt = README.read_text()
    assert "## What's tested" in txt
    assert "Offline only" in txt