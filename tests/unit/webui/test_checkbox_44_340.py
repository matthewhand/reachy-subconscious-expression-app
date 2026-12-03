"""#340 — settings checkbox/radio reach 44px on all viewports."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
STYLE = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "static" / "style.css"
)


def test_settings_checkbox_radio_44px():
    css = STYLE.read_text()
    block = css.split(
        'body[data-in-settings="true"] main :is(input[type="checkbox"], input[type="radio"]) {',
        1,
    )[1].split("}", 1)[0]
    assert "44px" in block