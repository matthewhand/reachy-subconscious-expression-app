"""#410 — /personas/active/select no longer needs CSRF exempt (D7)."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SERVER = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "server.py"
)


def test_active_select_not_exempt():
    src = SERVER.read_text()
    block = src.split("_FORM_EXEMPT_PATHS = frozenset({", 1)[1].split("})", 1)[0]
    assert "/personas/active/select" not in block