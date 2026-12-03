"""#361 — quiet-mode help is honest when Announcement TTS is off."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SETTINGS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "templates" / "settings.html"
)


def test_quiet_help_requires_tts():
    html = SETTINGS.read_text()
    block = html.split("<h3>Quiet mode</h3>", 1)[1].split("</p>", 1)[0]
    assert "Announcement TTS on" in block