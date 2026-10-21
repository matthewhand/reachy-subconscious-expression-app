"""Schedule page is one Sleep (quiet) band — no duplicate Quiet lane."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.webui import server

JS = Path("reachy_subconscious_expression_app/webui/static/schedule.js")
EDITOR = Path(
    "reachy_subconscious_expression_app/webui/templates/_schedule_editor.html"
)
SETTINGS = Path(
    "reachy_subconscious_expression_app/webui/templates/settings.html"
)


def test_schedule_js_has_one_sleep_quiet_lane():
    js = JS.read_text(encoding="utf-8")
    assert "Sleep (quiet)" in js
    assert "{ key: 'quiet'" not in js
    assert "state.quiet" not in js


def test_schedule_editor_legend_is_single_band():
    html = EDITOR.read_text(encoding="utf-8")
    assert "Sleep (quiet)" in html
    assert "rh-sw-quiet" not in html
    assert html.lower().count("quiet") >= 1  # wording in the live copy
    # One sleep chip, one guard chip — no separate Quiet chip.
    assert html.count("rh-sw-") == 2


def test_settings_uses_sleep_quiet_wording():
    html = SETTINGS.read_text(encoding="utf-8")
    assert "Sleep (quiet)" in html
    client = TestClient(server.app)
    page = client.get("/settings").text
    assert "Sleep (quiet)" in page
    assert 'data-testid="night-volume-panel"' in page
