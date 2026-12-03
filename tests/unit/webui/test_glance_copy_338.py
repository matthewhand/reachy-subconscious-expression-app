"""#338 — glance uses one canonical 'active, not chatting' line."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
JS = (
    REPO
    / "reachy_subconscious_expression_app"
    / "webui"
    / "static"
    / "glance_mode.js"
)


def test_single_canonical_not_chatting_constant():
    src = JS.read_text()
    assert "const GLANCE_ACTIVE_NOT_CHATTING" in src
    # the old duplicated literals are gone
    assert "Hang up is idle until a chat starts" not in src
    assert "change persona above" not in src