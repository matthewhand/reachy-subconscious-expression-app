"""#387 — signals blurb keeps thresholds API-only (no editor implied)."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SIGNALS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "templates" / "signals.html"
)


def test_blurb_thresholds_api_only():
    html = SIGNALS.read_text()
    assert "API-only" in html
    assert "no WebUI editor" in html
    assert "Core & behaviour" not in html