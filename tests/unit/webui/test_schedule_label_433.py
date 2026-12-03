"""#433 — glance scheduleNow label states (quiet/day/off/unavailable)."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
JS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "static" / "glance_mode.js"
)


def test_schedule_now_labels():
    src = JS.read_text()
    assert "Quiet-hours schedule is off" in src
    assert "No quiet-hours window" in src
    assert "Sleep (quiet) scheduled until" in src
    assert "Sleep (quiet) scheduled from" in src
    assert "Quiet-hours schedule unavailable" in src