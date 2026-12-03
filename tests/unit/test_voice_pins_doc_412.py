"""#412 — VOICE_UNIFICATION documents the announce_engine pin inventory."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DOC = REPO / "docs" / "VOICE_UNIFICATION.md"


def test_pin_inventory_documented():
    txt = DOC.read_text()
    assert "Known `announce_engine=\"piper\"` pins" in txt
    assert "narrator/__main__.py" in txt