"""Shared helpers for Live page contract tests across sibling modules.

Drives the shipped templates + contract for real-path testing (no archaeology).
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.webui import live_page_contract as contract


def fetch_live(client: TestClient, slug: str) -> str:
    """Fetch the rendered HTML for a live slug. Real path through the app."""
    r = client.get(f"/{slug}")
    assert r.status_code == 200, f"live page {slug} returned {r.status_code}"
    return r.text


_TMPL_DIR = Path(__file__).parent.parent / "reachy_subconscious_expression_app/webui/templates"


def assert_live_contract(slug: str, html: str, *, require_patterns: bool = True) -> None:
    """Assert the live page passes the single-source contract.
    Always validates structural + scaffolding on the *rendered* result.
    For data-wiring patterns (required_template_patterns), *always* loads the
    actual shipped source template so we prove the real jinja in the template
    (not just what happens to be in the rendered output).
    """
    errs = contract.check(slug, html)
    assert errs == [], f"contract violations for {slug}: {errs}"

    if require_patterns:
        src_path = _TMPL_DIR / f"{slug}.html"
        if src_path.exists():
            src = src_path.read_text(encoding="utf-8")
            # Force pattern check even if rendered text was passed
            c = contract.CONTRACTS.get(slug, {})
            pat_errs = []
            for pat in c.get("required_template_patterns", []):
                if not contract._has_pattern(src, pat):
                    pat_errs.append(f"missing required data-wiring pattern: {pat}")
            # also run full check on source for scaffolding
            src_errs = [e for e in contract.check(slug, src) if "scaffolding" in e or "data-wiring" in e]
            all_errs = pat_errs + src_errs
            assert not all_errs, f"wiring/scaffolding violations in source for {slug}: {all_errs}"
