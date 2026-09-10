"""Gates-only evidence ONLY for Verification plan steps 1-4 (full webui capture + atomic MUST be external).

This file:
- imports server (triggers gate) + inspects NAV_GROUPS/SETTINGS_NAV/SIMPLE_LIVE_SLUGS
- loads every live+behavior source template and asserts contract.check(slug, src) == []

NO subprocess of full suite here. Full 0f evidence (incl atomic runs) is captured externally via timeout shell to implementer/ (see full_webui_transcript.txt which must contain real pytest dots+summary from run including atomic, and verif_*.txt raw outputs).
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import reachy_subconscious_expression_app.webui.server as server_mod
from reachy_subconscious_expression_app.webui import live_page_contract as contract


def test_verification_plan_import_and_nav():
    # 1. gating: import triggers gate
    assert hasattr(server_mod, "SIMPLE_LIVE_SLUGS")
    assert hasattr(server_mod, "NAV_GROUPS")
    assert hasattr(server_mod, "SETTINGS_NAV")
    # Tabless shell: no operational top-nav items
    live_items = [item for _, items in server_mod.NAV_GROUPS for item in items]
    assert live_items == []
    assert server_mod.SIMPLE_LIVE_SLUGS == {"glance"}
    settings_nav = server_mod.SETTINGS_NAV
    has_settings = False
    has_signals = False
    for s in settings_nav:
        if "settings" in str(s).lower():
            has_settings = True
        if "signals" in str(s).lower():
            has_signals = True
    assert has_settings
    assert has_signals
    print("SETTINGS buckets present:", len(server_mod.SETTINGS_NAV), "groups")


SIMPLE_LIVE = sorted(list(server_mod.SIMPLE_LIVE_SLUGS)) + ["behavior"]


@pytest.mark.parametrize("slug", SIMPLE_LIVE)
def test_verification_plan_live_contracts(slug):
    # 2. gating: every live + behavior passes contract on source
    if slug == "behavior":
        src = (server_mod.HERE / "templates/behavior.html").read_text()
    else:
        src = (server_mod.HERE / "templates" / f"{slug}.html").read_text()
    # per verif plan step2: additionally assert + cross-check heavy BEFORE relying on contract
    # (type="range" allowed since 3a5bc0a — live_page_contract whitelists button|hidden|range)
    for bad in ("<form", "<select", "<textarea", "x-model", "personas-split", "Edit connectors", "config deleted"):
        assert bad not in src.lower(), f"{slug} has remnant {bad}"
    # config fetches forbidden (operational /state /wake /control ok for live)
    if "fetch(" in src.lower() and ("/config" in src.lower() or "/integrations/config" in src.lower()):
        assert False, f"{slug} has config fetch remnant"
    # also cross check for heavy input groups in live (same whitelist as STRUCTURAL_FORBIDDEN)
    import re as _re
    if _re.search(r'<input\b(?![^>]*\btype=["\']?(?:button|hidden|range)["\']?)', src.lower()):
        assert False, f"{slug} has non-button input"
    errs = contract.check(slug, src)
    assert errs == [], f"{slug} contract violations: {errs}"


# NOTE: full_webui_tests moved outside collection per strategist (see capture step in evidence).
# This test file now only does fast gates-only steps 1-4 (import, contracts, registry).
# Full suite evidence captured externally: pytest ... | tee $SCRATCH/full_webui_transcript.txt
