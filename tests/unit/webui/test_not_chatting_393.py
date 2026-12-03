"""#393 — single canonical GLANCE_ACTIVE_NOT_CHATTING constant."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
JS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "static" / "glance_mode.js"
)


def test_single_not_chatting_constant():
    src = JS.read_text()
    assert src.count("const GLANCE_ACTIVE_NOT_CHATTING") == 1
    # no duplicate literal
    assert src.count("Awake — not chatting. Speak when ready.") == 1
    assert src.count("return GLANCE_ACTIVE_NOT_CHATTING") >= 2