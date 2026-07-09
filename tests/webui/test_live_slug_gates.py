"""Dedicated gate for Live page simplicity per slug.

One place asserts that every SIMPLE_LIVE_SLUG (+ behavior) renders a minimal
monitoring+actions page that passes the contract (no config forms, x-model,
complex sub-UIs etc.). This splits page-DOM concerns from API/route tests.

Uses the shared helpers so siblings stay pure.
"""
import pytest
from fastapi.testclient import TestClient

import reachy_subconscious_expression_app.webui.server as server_mod
from tests.webui.live_slug_helpers import fetch_live, assert_live_contract


SIMPLE_LIVE_SLUGS = sorted(list(server_mod.SIMPLE_LIVE_SLUGS)) + ["behavior"]


@pytest.mark.parametrize("slug", SIMPLE_LIVE_SLUGS)
def test_live_page_passes_contract(slug):
    client = TestClient(server_mod.app)
    if slug == "behavior":
        # remnant stub not directly routable as 200 html (redirects via /behaviours)
        from pathlib import Path
        html = (server_mod.HERE / "templates/behavior.html").read_text()
    else:
        html = fetch_live(client, slug)
    assert_live_contract(slug, html)
