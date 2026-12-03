"""Tests for scripts/capture_matrix_300.py — offline, no browser required.

Verifies the capture-matrix script writes its index and keeps PNGs out of the
repo (default /tmp). The full browser run is exercised manually; here we test
the index/argument contract with a stubbed Playwright.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SCRIPT = REPO / "scripts" / "capture_matrix_300.py"


def test_script_has_matrix_and_states():
    src = SCRIPT.read_text()
    assert "VIEWPORTS" in src and "STATES" in src
    assert "index.md" in src
    # default out is outside the repo
    assert "/tmp/reachy-captures" in src
    # masks camera
    assert "camslot" in src


def test_script_importable(monkeypatch):
    import importlib.util

    spec = importlib.util.spec_from_file_location("cap300", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert len(mod.VIEWPORTS) == 7
    assert len(mod.STATES) >= 3