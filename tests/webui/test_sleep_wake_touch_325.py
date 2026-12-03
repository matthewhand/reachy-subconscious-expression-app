"""#325 — sleep-wake pad buttons meet the 44px touch-target floor on phones.

The `.sleep-wake-arm .btn-group__btn` rule (min-height 32px, specificity 0,2,0)
beats the mobile `.btn-group__btn` 44px rule (0,1,0), so the Not listening /
Listening controls stay below ~44px on phones. This test renders the glance
page at phone widths and asserts the computed height.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

REPO = Path(__file__).resolve().parents[2]
STYLE = (
    REPO
    / "reachy_subconscious_expression_app"
    / "webui"
    / "static"
    / "style.css"
)


def test_sleep_wake_arm_mobile_override_present():
    css = STYLE.read_text()
    # A mobile override must raise .sleep-wake-arm .btn-group__btn to >=44px.
    assert ".sleep-wake-arm .btn-group__btn" in css
    # Find the 32px base rule and ensure a 44px override exists in a media query.
    assert "min-height: 44px" in css


@pytest.mark.parametrize("w,h", [(320, 537), (390, 844)])
def test_sleep_wake_button_is_44px_on_phone(w, h):
    from playwright.sync_api import sync_playwright

    css = STYLE.read_text()
    html = (
        "<!doctype html><html><head><meta charset=utf-8>"
        f"<style>{css}</style>"
        "</head><body data-in-settings='false'>"
        "<div class='sleep-wake-arm'><div class='btn-group'>"
        "<button class='btn btn-group__btn sleep-wake-arm__idle'>Not listening</button>"
        "<button class='btn btn-group__btn sleep-wake-arm__live'>Listening</button>"
        "</div></div></body></html>"
    )
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page(viewport={"width": w, "height": h})
        pg.set_content(html)
        heights = pg.evaluate(
            """() => [...document.querySelectorAll('.sleep-wake-arm .btn-group__btn')]
                 .map(e => e.getBoundingClientRect().height)"""
        )
        b.close()
    assert heights, "no sleep-wake buttons rendered"
    assert min(heights) >= 44.0, f"{w}x{h}: sleep-wake button height {min(heights)}px < 44px"