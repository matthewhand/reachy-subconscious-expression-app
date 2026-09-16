"""Phone-first viewport bands: hide extras on phone, add back on tablet/desktop."""

from __future__ import annotations

from pathlib import Path

CSS = Path("reachy_subconscious_expression_app/webui/static/style.css").read_text(
    encoding="utf-8"
)
BASE = Path("reachy_subconscious_expression_app/webui/templates/base.html").read_text(
    encoding="utf-8"
)
GLANCE = Path(
    "reachy_subconscious_expression_app/webui/templates/glance.html"
).read_text(encoding="utf-8")
DOCS = Path("docs/VIEWPORTS.md").read_text(encoding="utf-8")


def test_viewport_bands_are_phone_tablet_desktop():
    assert 'MQ_PHONE = "(max-width: 700px)"' in BASE
    assert "MQ_TABLET" in BASE
    assert "viewportBand()" in BASE
    assert 'data-viewport", band' in BASE


def test_phone_kiosk_swipes_and_uses_big_targets():
    assert "scroll-snap-type: x mandatory" in CSS
    assert "mode-pad-grid" in GLANCE
    assert "mode-pad-toggles" in GLANCE
    phone = CSS.split("Phone: bigger targets, fewer options")[1].split(
        "Tablet: bring back"
    )[0]
    assert "min-height: 52px" in phone
    assert "min-height: 48px" in phone
    assert "toggle-object-detection" in phone
    assert "display: none !important" in phone
    assert '[data-testid="modes-schedule"]' in phone
    assert '[data-testid="sleep-wake-pad"]' in phone
    assert "display: flex !important" in phone
    assert 'data-overlay-puppet="on"] .mode-card' in phone
    assert 'html[data-viewport="tablet"][data-compact="on"]' in CSS
    js = Path(
        "reachy_subconscious_expression_app/webui/static/kiosk_swipe.js"
    ).read_text(encoding="utf-8")
    assert "getBoundingClientRect" in js


def test_tablet_adds_lab_and_schedule_icons():
    assert 'html[data-viewport="tablet"]' in CSS
    assert 'html[data-viewport="tablet"] .hud-island--safety [data-testid="topbar-lab"]' in CSS
    assert 'html[data-viewport="tablet"] .hud-island--safety [data-testid="topbar-schedule"]' in CSS


def test_kiosk_compact_does_not_default_to_puppet_drawer():
    assert 'if (stage === "kiosk") return "none"' in BASE
    assert "estop-label-short" in BASE
    assert "killBusy ? '…' : 'E'" in BASE
    assert "page-essay" in Path(
        "reachy_subconscious_expression_app/webui/templates/wake_words.html"
    ).read_text(encoding="utf-8")
    assert "html[data-viewport=\"phone\"] .page-essay" in CSS


def test_viewports_doc_explains_progressive_disclosure():
    assert "phone-first" in DOCS.lower()
    assert "Cam → Modes → Audio" in DOCS or "Cam -> Modes -> Audio" in DOCS
    assert "Tablet" in DOCS
    assert "Desktop" in DOCS
