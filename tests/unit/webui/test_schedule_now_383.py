"""#383 — mode-schedule NOW marker is a clock position, not a lifecycle badge.

The schedule marker is a time-of-day position indicator (always valid); the
lifecycle NOW badge is separately gated by lifecycleConfirmed (#364).
"""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
GLANCE = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "templates" / "glance.html"
)
JS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "static" / "glance_mode.js"
)


def test_schedule_now_is_clock_marker():
    html = GLANCE.read_text()
    assert 'class="mode-schedule__now"' in html
    js = JS.read_text()
    # it is driven by scheduleNowPct (a clock position)
    assert "scheduleNowPct = now / 14.4" in js