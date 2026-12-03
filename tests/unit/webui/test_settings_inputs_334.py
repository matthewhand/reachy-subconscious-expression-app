"""#334 — settings inputs have a usable width on phones."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
STYLE = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "static" / "style.css"
)


def test_settings_input_mobile_width_rule():
    css = STYLE.read_text()
    # a mobile override widens .setting-control--narrow.
    assert ".setting-control--narrow { width: 100%" in css