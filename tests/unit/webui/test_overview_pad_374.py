"""#374 — overview strip and Active pad share one robotState (verify)."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
JS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "static" / "glance_mode.js"
)


def test_single_robot_state_no_duplicate():
    src = JS.read_text()
    assert src.count("robotState: null") == 1
    assert "overviewState" not in src
    assert "padState" not in src