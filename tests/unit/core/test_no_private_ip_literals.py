"""Tracked source/docs/tests must not contain private IPs or LAN hostnames.

Loopback (127.0.0.1 / localhost / ::1) is allowed for on-robot services.
XDG paths such as ``~/.local/state`` are paths, not hostnames, and are
allowed. Vendor minified bundles are skipped.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

# RFC1918 literals. Loopback is not in this set.
PRIVATE_IP = re.compile(
    r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
    r"|192\.168\.\d{1,3}\.\d{1,3}"
    r"|172\.(?:1[6-9]|2\d|3[0-1])\.\d{1,3}\.\d{1,3})\b"
)

# A DNS label plus the mDNS TLD. Built from parts so this file never
# contains a hostname literal the scanner would flag on itself.
# ``~/.local/`` XDG paths have a slash immediately before the TLD (no
# label) and are not a match. Classifier snippets such as
# ``endswith(".local")`` are also a bare TLD, not a hostname.
_MDNS_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_MDNS_TLD = "local"
LAN_HOSTNAME = re.compile(
    rf"\b{_MDNS_LABEL}" + re.escape("." + _MDNS_TLD) + r"\b"
)

HOME_POLLEN = re.compile("/" + "home" + "/" + "pollen")
WORKSTATION_HOST = re.compile(
    r"\b(?:" + "ubuntu" + "-" + "max" + r"|" + "team" + "stinky" + r")\b",
    re.IGNORECASE,
)
PRIVATE_REPO_URL = re.compile(
    r"https?://github\.com/[^/\s]+/[^/\s)]+" + "-" + "private",
    re.IGNORECASE,
)

REPO = Path(__file__).resolve().parents[3]

# Documentation that names RFC1918 ranges on purpose. None today.
RFC_DOC_PATHS: frozenset[str] = frozenset()

# Files allowed to mention an mDNS hostname (this scanner describes the rule).
ALLOWED_LAN_HOSTNAME_PATHS: frozenset[str] = frozenset({
    "tests/unit/core/test_no_private_ip_literals.py",
})

ALLOWED_HOME_PATHS: frozenset[str] = frozenset()

SKIP_PATH_PARTS = (
    "/vendor/",
    "webui/static/vendor/",
    ".egg-info/",
)


def _tracked() -> list[str]:
    r = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=REPO,
        check=False,
        capture_output=True,
    )
    out = r.stdout or b""
    return [p.decode("utf-8", "replace") for p in out.split(b"\0") if p]


def _skip(rel: str) -> bool:
    if rel.endswith(".png") or rel.endswith(".jpg") or rel.endswith(".woff2"):
        return True
    return any(part in rel for part in SKIP_PATH_PARTS)


def test_tracked_files_have_no_private_ip_or_lan_hostname_literals():
    bad_ip: list[str] = []
    bad_host: list[str] = []
    bad_home: list[str] = []
    bad_workstation: list[str] = []
    bad_private_repo: list[str] = []
    for rel in _tracked():
        if _skip(rel):
            continue
        path = REPO / rel
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        if PRIVATE_IP.search(text) and rel not in RFC_DOC_PATHS:
            bad_ip.append(rel)
        if LAN_HOSTNAME.search(text) and rel not in ALLOWED_LAN_HOSTNAME_PATHS:
            bad_host.append(rel)
        if HOME_POLLEN.search(text) and rel not in ALLOWED_HOME_PATHS:
            bad_home.append(rel)
        if WORKSTATION_HOST.search(text):
            bad_workstation.append(rel)
        if PRIVATE_REPO_URL.search(text):
            bad_private_repo.append(rel)
    assert bad_ip == [], (
        "private IP literals (RFC1918) in tracked files: " + ", ".join(bad_ip[:12])
    )
    assert bad_host == [], (
        "LAN mDNS hostnames in tracked files: " + ", ".join(bad_host[:12])
    )
    assert bad_home == [], f"device home paths in {bad_home[:8]}"
    assert bad_workstation == [], f"personal workstation hostnames in {bad_workstation[:8]}"
    assert bad_private_repo == [], f"private repo URLs in {bad_private_repo[:8]}"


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
        assert not LAN_HOSTNAME.search(text), f"LAN hostname in {p}"
        assert not HOME_POLLEN.search(text), f"home path in {p}"


def test_example_llama_server_unit_uses_default_port():
    text = (REPO / "deploy" / "reachy-device-llm.service.example").read_text(
        encoding="utf-8")
    assert "--port 8091" in text
    assert "--port 8080" not in text


def test_lan_hostname_regex_matches_mdns_hosts_not_xdg_paths():
    tld = _MDNS_TLD
    assert LAN_HOSTNAME.search("http://printer." + tld + ":80")
    assert LAN_HOSTNAME.search("Home-Assistant." + tld)
    assert not LAN_HOSTNAME.search("~/.local/state/reachy/")
    assert not LAN_HOSTNAME.search('host.endswith(".' + tld + '")')
    assert not LAN_HOSTNAME.search("localhost")
    assert not LAN_HOSTNAME.search("proxy.lan")
    assert not LAN_HOSTNAME.search("local_pipeline")
    self_rel = "tests/unit/core/test_no_private_ip_literals.py"
    assert self_rel in ALLOWED_LAN_HOSTNAME_PATHS
