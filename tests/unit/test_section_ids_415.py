"""#415 — settings smoke test asserts each section id renders (verify)."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TESTS = REPO / "tests" / "webui" / "test_settings_page.py"


def test_section_id_smoke_present():
    src = TESTS.read_text()
    assert "test_every_section_id_renders" in src
    assert 'data-section="{sec.id}"' in src