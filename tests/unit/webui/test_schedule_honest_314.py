"""#314 — schedule page is honest about the guard-hours editor being unavailable.

Product decision: no live guard-hours write yet (read-only). The page must say
so plainly rather than imply a working editor.
"""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SCHEDULE = (
    REPO
    / "reachy_subconscious_expression_app"
    / "webui"
    / "templates"
    / "schedule.html"
)


def test_schedule_page_is_honest_about_read_only():
    html = SCHEDULE.read_text()
    assert "read-only" in html.lower() or "not yet" in html.lower()
    # must not claim a working editor
    assert "editor opens in a dialog" not in html