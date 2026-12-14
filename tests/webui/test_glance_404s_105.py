"""Issue #105 — /glance must not 404-spam missing meshes or an empty capture."""
from __future__ import annotations

import pytest

pytest.importorskip("playwright.sync_api")

from tests.webui.test_workspace_ui_68 import base_url, browser, mk  # noqa: E402, F401


def test_glance_does_not_404_meshes_or_empty_capture(mk):
    p = mk(1280, 720)
    bad: list[str] = []

    def on_response(resp):
        url = resp.url
        if resp.status != 404:
            return
        if "/static/robot-3d/meshes/" in url or "/guard/latest_capture" in url:
            bad.append(f"{resp.status} {url}")

    p.pg.on("response", on_response)
    p.pg.goto(f"{p.base}/glance?mode=puppet", wait_until="domcontentloaded")
    p.pg.wait_for_timeout(2800)
    assert bad == [], bad
    # mesh-index (when wired) or latest_capture must not be a 404
    idx = p.pg.evaluate("""async () => {
      const r = await fetch('/robot-3d/mesh-index');
      return {status: r.status, body: await r.json().catch(() => null)};
    }""")
    assert idx["status"] == 200, idx
    cap = p.pg.evaluate("""async () => {
      const r = await fetch('/guard/latest_capture');
      return r.status;
    }""")
    assert cap == 204
    p.close()
