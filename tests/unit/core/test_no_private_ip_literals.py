"""Changed files must not grow RFC1918 literals or device home paths."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

PRIVATE_IP = re.compile(
    r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
    r"|192\.168\.\d{1,3}\.\d{1,3}"
    r"|172\.(?:1[6-9]|2\d|3[0-1])\.\d{1,3}\.\d{1,3})\b"
)
HOME_POLLEN = re.compile("/" + "home" + "/" + "pollen")
REPO = Path(__file__).resolve().parents[3]


def _diff_against_master() -> str:
    r = subprocess.run(
        ["git", "diff", "origin/master", "--"],
        cwd=REPO,
        check=False,
        capture_output=True,
        text=True,
    )
    return (r.stdout or "") + (r.stderr or "")


def test_diff_has_no_private_ip_or_home_literals():
    diff = _diff_against_master()
    bad_ip: list[str] = []
    bad_home: list[str] = []
    for line in diff.splitlines():
        if not line.startswith("+") or line.startswith("+++"):
            continue
        if PRIVATE_IP.search(line):
            bad_ip.append(line)
        if HOME_POLLEN.search(line):
            bad_home.append(line)
    assert bad_ip == [], f"private IP literals in diff: {bad_ip[:8]}"
    assert bad_home == [], f"device home paths in diff: {bad_home[:8]}"


def test_new_scope_docs_and_module_have_no_private_ips():
    paths = [
        REPO / "reachy_subconscious_expression_app" / "core" / "processing_scope.py",
        REPO / "docs" / "PROCESSING_SCOPE.md",
        REPO / "docs" / "ON_DEVICE_LLM.md",
    ]
    paths.extend(sorted((REPO / "deploy").glob("*")))
    missing_required = [
        p for p in paths
        if p.name in {"processing_scope.py", "PROCESSING_SCOPE.md", "ON_DEVICE_LLM.md"}
        and not p.exists()
    ]
    assert not missing_required, f"missing: {missing_required}"
    for p in paths:
        if not p.is_file():
            continue
        text = p.read_text(encoding="utf-8")
        assert not PRIVATE_IP.search(text), f"private IP in {p}"
        assert not HOME_POLLEN.search(text), f"home path in {p}"
