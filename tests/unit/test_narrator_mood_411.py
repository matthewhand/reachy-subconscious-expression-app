"""#411 — narrator mood uses STATUS.md discrete mood, not live M27 (D16)."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
BCAST = (
    REPO / "reachy_subconscious_expression_app" / "narrator" / "broadcast.py"
)


def test_narrator_mood_from_status():
    src = BCAST.read_text()
    assert "STATUS_MD" in src
    assert "deliberately not the live M27" in src
    assert "mood_from_status" in src