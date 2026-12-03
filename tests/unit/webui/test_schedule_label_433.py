"""#433 — glance scheduleNow label states (quiet/day/off/unavailable)."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
JS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "static" / "glance_mode.js"
)


def test_schedule_now_labels():
    src = JS.read_text()
    block = src.split("scheduleNowPct = now / 14.4", 1)[1].split("scheduleNext", 1)[0]
    assert "Quiet-hours schedule is off" in block
    assert "No quiet-hours window" in block
    assert "Sleep (quiet) scheduled until" in block
    assert "Sleep (quiet) scheduled from" in block
    assert "Quiet-hours schedule unavailable" in block