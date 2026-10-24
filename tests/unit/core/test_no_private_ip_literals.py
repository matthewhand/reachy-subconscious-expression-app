"""Tracked code/tests/docs/deploy must not grow RFC1918 or device home paths.

A diff-against-master check is a no-op after merge. Scan the tree instead.
Existing offenders stay on an explicit allow-list; new files must stay clean.
RFC-style docs that discuss private ranges may be listed in ``RFC_DOC_PATHS``.
"""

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
SCAN_ROOTS = (
    "reachy_subconscious_expression_app/",
    "tests/",
    "docs/",
    "deploy/",
)

# Documentation that names RFC1918 ranges on purpose. None today.
RFC_DOC_PATHS: frozenset[str] = frozenset()

# Legacy files that already contain private literals. Do not add new paths
# here except RFC docs.
ALLOWED_PRIVATE_IP_PATHS: frozenset[str] = frozenset({
    "docs/ARCHITECTURE.html",
    "docs/README.md",
    "docs/WAKE_PIPELINES.md",
    "reachy_subconscious_expression_app/agents/__init__.py",
    "reachy_subconscious_expression_app/agents/registry.py",
    "reachy_subconscious_expression_app/core/credentials.py",
    "reachy_subconscious_expression_app/core/service_tracker.py",
    "reachy_subconscious_expression_app/llm/llm_models.py",
    "reachy_subconscious_expression_app/tts/speech_target.py",
    "reachy_subconscious_expression_app/webui/routers/agents.py",
    "reachy_subconscious_expression_app/webui/state_source.py",
    "reachy_subconscious_expression_app/webui/static/architecture.html",
    "reachy_subconscious_expression_app/webui/templates/agents.html",
    "tests/unit/agents/test_agents.py",
    "tests/unit/conversation/test_wake_pipelines.py",
    "tests/unit/core/test_credentials.py",
    "tests/unit/guard/test_guard_vision_deeppass.py",
    "tests/unit/integrations/test_ha_tools.py",
    "tests/unit/integrations/test_integrations.py",
    "tests/unit/integrations/test_mcp_launch.py",
    "tests/unit/llm/test_llm_harness.py",
    "tests/unit/llm/test_llm_health.py",
    "tests/unit/llm/test_llm_models.py",
    "tests/webui/test_activations_timeline.py",
    "tests/webui/test_agents_status_card.py",
    "tests/webui/test_auth_hardening_56.py",
    "tests/webui/test_auth_tiers.py",
    "tests/webui/test_express_picker.py",
    "tests/webui/test_power_routes.py",
    "tests/webui/test_rate_limit.py",
    "tests/webui/test_routing_board.py",
    "tests/webui/test_services_status_routes.py",
    "tests/webui/test_state_badges.py",
    "tests/webui/test_topbar_thumb.py",
    "tests/webui/test_voice_deps.py",
    "tests/webui/test_voice_network_config.py",
}) | RFC_DOC_PATHS

ALLOWED_HOME_PATHS: frozenset[str] = frozenset({
    "docs/DEPLOY.md",
    "docs/UI_SCREENSHOT_ITERATE_LATEST.md",
})


def _tracked(root: str) -> list[str]:
    r = subprocess.run(
        ["git", "ls-files", "-z", root],
        cwd=REPO,
        check=False,
        capture_output=True,
    )
    out = r.stdout or b""
    return [p.decode("utf-8", "replace") for p in out.split(b"\0") if p]


def test_tracked_tree_has_no_unallowed_private_ip_or_home_literals():
    bad_ip: list[str] = []
    bad_home: list[str] = []
    for root in SCAN_ROOTS:
        for rel in _tracked(root):
            path = REPO / rel
            if not path.is_file():
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            if PRIVATE_IP.search(text) and rel not in ALLOWED_PRIVATE_IP_PATHS:
                bad_ip.append(rel)
            if HOME_POLLEN.search(text) and rel not in ALLOWED_HOME_PATHS:
                bad_home.append(rel)
    assert bad_ip == [], f"private IP literals in {bad_ip[:8]}"
    assert bad_home == [], f"device home paths in {bad_home[:8]}"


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


def test_example_llama_server_unit_uses_default_port():
    text = (REPO / "deploy" / "reachy-device-llm.service.example").read_text(
        encoding="utf-8")
    assert "--port 8091" in text
    assert "--port 8080" not in text
