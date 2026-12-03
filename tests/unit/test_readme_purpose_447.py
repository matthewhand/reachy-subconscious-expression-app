"""#447 — README has a Purpose section."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
README = REPO / "README.md"


def test_purpose_section():
    txt = README.read_text()
    assert "## Purpose" in txt
    assert "Reachy, present." in txt