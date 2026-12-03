"""#353 — signals blurb has honest homes for thresholds + 2D HUD."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SIGNALS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "templates" / "signals.html"
)


def test_signals_blurb_honest_homes():
    html = SIGNALS.read_text()
    assert "API-only" in html
    assert "/ambient_noise/thresholds" in html
    assert "not rendered here" in html
    # must not route thresholds to Core & behaviour
    assert "Core & behaviour" not in html