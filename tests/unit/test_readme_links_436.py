"""#436 — README internal relative links resolve to existing files."""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
README = REPO / "README.md"


def test_readme_internal_links_resolve():
    txt = README.read_text()
    for m in re.finditer(r"\]\(([^)]+)\)", txt):
        target = m.group(1)
        if target.startswith(("http://", "https://", "#", "mailto:")):
            continue
        path = target.split("#", 1)[0]
        assert (REPO / path).exists(), f"broken README link: {target}"