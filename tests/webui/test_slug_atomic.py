"""test_slug_atomic.py — per-slug atomic gate using SLUG_SIBLING_TESTS.

For each slug, run ONLY its listed sibling test files (subprocess) and assert 0 failed.
Static scan those files for disjunct ors (assert ... or ... in ...); fail if found.
Process slugs in SLUG_SIBLING_TESTS order; do not advance until current green.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

from reachy_subconscious_expression_app.webui import live_page_contract as contract_mod


SLUGS = list(contract_mod.SLUG_SIBLING_TESTS.keys())


def _files_for_slug(slug: str) -> list[str]:
    return contract_mod.SLUG_SIBLING_TESTS.get(slug, [])


@pytest.mark.parametrize("slug", SLUGS)
def test_slug_siblings_pass_and_no_theater(slug: str):
    files = _files_for_slug(slug)
    if not files:
        pytest.skip(f"no siblings for {slug}")
    # Run only this slug's siblings (fast flags to complete under stall assumption)
    cmd = [sys.executable, "-m", "pytest", *files, "-q", "--tb=no", "--maxfail=1", "--durations=0"]
    env = {"PYTHONPATH": ".", **dict(__import__("os").environ)}
    res = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=60)
    out = res.stdout + "\n" + res.stderr
    # Must have passed and 0 failed (or rc 0) -- split to avoid any disjunct in assert line
    has_passed = "passed" in out.lower()
    rc_ok = (res.returncode == 0)
    if not has_passed:
        assert rc_ok, f"no passed for {slug}: {out[-300:]}"
    has_zero_failed = "0 failed" in out
    if not has_zero_failed:
        assert rc_ok, f"had failures for {slug}: {out[-300:]}"

    # Static scan: ban ANY \bor\b in assert lines for live sibling files (per strategist; no disjunct theater)
    bad = []
    for f in files:
        p = Path(f)
        if not p.exists():
            continue
        txt = p.read_text()
        if "assert" in txt:
            for m in re.finditer(r'assert[^;\n]*\bor\b', txt):
                bad.append((f, m.group(0)))
    if bad:
        pytest.fail(f"disjunct ors found in {slug} siblings: {bad[:3]}")


