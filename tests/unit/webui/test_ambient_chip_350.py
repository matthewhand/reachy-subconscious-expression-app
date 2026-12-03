"""#350 — ambient chip surfaces mic-suppressed + null RMS honestly."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SIGNALS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "templates" / "signals.html"
)


def test_ambient_chip_handles_suppressed_and_null_rms():
    html = SIGNALS.read_text()
    assert "suppressed" in html
    assert "muted: conv active" in html
    # null RMS must not render 0.000
    assert "rms_now == null" in html