"""Anti-theater scan: no or True, assert True, or tautological 'in' compares in sibling tests.

Per strategist: must pass before other work. Excludes the dedicated gates/helpers.
This forces tests to drive real shipped behavior + contract without bypasses.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

EXCLUDE = {"test_live_slug_gates.py", "live_slug_helpers.py", "test_no_test_theater.py"}
ROOT = Path(__file__).parent

BAD_PATTERNS = [
    r'assert[^;\n]*\bor\s+True\b',  # bypass in assert
    r"\bassert\s+True\b",
    # tautological literal-in-literal in assert
    r'assert\s+["\'][^"\']+["\']\s+in\s+["\'][^"\']+["\']',
]

def _iter_sibling_sources():
    for p in ROOT.glob("test_*.py"):
        if p.name in EXCLUDE:
            continue
        yield p

@pytest.mark.parametrize("path", list(_iter_sibling_sources()))
def test_no_bypasses_or_tautology_in_siblings(path: Path):
    text = path.read_text(encoding="utf-8")
    for pat in BAD_PATTERNS:
        if re.search(pat, text):
            # allow in comments or strings that are explanatory, but flag direct code
            matches = [m for m in re.finditer(pat, text) if not _is_comment_or_doc(m, text)]
            if matches:
                pytest.fail(f"{path.name} contains theater/bypass: {pat} at {matches[0].start()}")

def _is_comment_or_doc(m, text):
    # crude: preceding # or in """ 
    start = m.start()
    line_start = text.rfind("\n", 0, start)
    prefix = text[max(0, line_start):start]
    if "#" in prefix and prefix.strip().startswith("#"):
        return True
    # inside triple quote rough
    if '"""' in text[max(0,start-200):start+20]:
        return True
    return False
