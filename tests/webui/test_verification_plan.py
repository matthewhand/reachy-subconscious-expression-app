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
    nav_live = [g for g in server_mod.NAV_GROUPS if g[0] == "Live"]
    assert nav_live, "Live bucket missing"
    nav_groups = server_mod.NAV_GROUPS
    settings_nav = server_mod.SETTINGS_NAV
    # split to explicit loops (no 'or' expr near assert, per critical review)
    has_configure = False
    for g in nav_groups:
        if "Configure" in str(g):
            has_configure = True
            break
    has_settings = False
    for s in settings_nav:
        if "settings" in str(s).lower():
            has_settings = True
            break
    assert has_configure
    assert has_settings
    print("NAV/SETTINGS buckets present:", len(server_mod.NAV_GROUPS), "groups")


SIMPLE_LIVE = sorted(list(server_mod.SIMPLE_LIVE_SLUGS)) + ["behavior"]


@pytest.mark.parametrize("slug", SIMPLE_LIVE)
def test_verification_plan_live_contracts(slug):
    # 2. gating: every live + behavior passes contract on source
    if slug == "behavior":
        src = (server_mod.HERE / "templates/behavior.html").read_text()
    else:
        src = (server_mod.HERE / "templates" / f"{slug}.html").read_text()
    # per verif plan step2: additionally assert + cross-check heavy BEFORE relying on contract
    for bad in ("<form", "<select", "<textarea", "x-model", "type=\"range\"", "type='range'", "personas-split", "Edit connectors", "config deleted"):
        assert bad not in src.lower(), f"{slug} has remnant {bad}"
    # config fetches forbidden (operational /state /wake /control ok for live)
    if "fetch(" in src.lower() and ("/config" in src.lower() or "/integrations/config" in src.lower()):
        assert False, f"{slug} has config fetch remnant"
    # also cross check for heavy input groups in live
    if "<input" in src.lower() and "type=\"button\"" not in src.lower() and "type='button'" not in src.lower():
        assert False, f"{slug} has non-button input"
    errs = contract.check(slug, src)
    assert errs == [], f"{slug} contract violations: {errs}"


# NOTE: full_webui_tests moved outside collection per strategist (see capture step in evidence).
# This test file now only does fast gates-only steps 1-4 (import, contracts, registry).
# Full suite evidence captured externally: pytest ... | tee $SCRATCH/full_webui_transcript.txt
