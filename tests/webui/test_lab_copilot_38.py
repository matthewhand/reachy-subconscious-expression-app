"""Issue #38: Lab Copilot must not say Applied for keys it cannot write.

docs/LAB.md: failures must show; never pretend a 500 was a save.
"""

from __future__ import annotations

import re
from pathlib import Path

COPILOT = (
    Path(__file__).resolve().parents[2]
    / "reachy_subconscious_expression_app" / "webui" / "templates"
    / "lab" / "copilot.html"
)
LAB_MD = Path(__file__).resolve().parents[2] / "docs" / "LAB.md"


def _copilot() -> str:
    return COPILOT.read_text(encoding="utf-8")


def _object_keys(html: str, name: str) -> list[str]:
    m = re.search(rf"var {name} = \{{(.*?)\n  \}};", html, re.S)
    assert m, f"missing var {name}"
    keys = []
    for line in m.group(1).splitlines():
        km = re.match(r"\s*'([a-zA-Z0-9_.]+)'\s*:", line)
        if km:
            keys.append(km.group(1))
    return keys


def _string_list(html: str, name: str) -> list[str]:
    m = re.search(rf"var {name} = \[([^\]]*)\]", html)
    assert m, f"missing var {name}"
    return re.findall(r"'([a-zA-Z0-9_.]+)'", m.group(1))


def test_every_meta_key_is_wired_or_refused():
    """DoD: every Copilot META key is either written by writeLive or refused."""
    html = _copilot()
    meta = _object_keys(html, "META")
    wired = _string_list(html, "COPILOT_WIRED")
    unwired = _string_list(html, "COPILOT_UNWIRED")
    assert meta, "META table is empty"
    assert set(meta) == set(wired) | set(unwired)
    assert not (set(wired) & set(unwired))
    assert "function writeLive" in html
    assert "Not wired yet — no endpoint" in html


def test_apply_waits_for_writeLive_before_marking_applied():
    html = _copilot()
    m = re.search(
        r"yes\.addEventListener\('click',\s*function\s*\(\)\s*\{(.*?)\n    \}\);",
        html, re.S)
    assert m, "Apply click handler missing"
    apply = m.group(1)
    assert re.search(r"writeLive\([^)]+\)\.then", apply)
    before, after = apply.split("writeLive(", 1)
    assert "applied[" not in before
    assert "applied[" in after
    assert "window.labFetch" in (
        Path(__file__).resolve().parents[2]
        / "reachy_subconscious_expression_app" / "webui" / "templates"
        / "lab" / "_base.html"
    ).read_text(encoding="utf-8")


def test_lab_md_cites_the_contract():
    text = LAB_MD.read_text(encoding="utf-8")
    assert "Failures must show" in text
    assert "test_lab_copilot_38.py" in text
