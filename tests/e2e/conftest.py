"""E2E test fixtures — boots the WebUI in a background uvicorn so Playwright
can drive a real browser against it. Skips cleanly when the chromium
headless-shell binary isn't installed.
"""

from __future__ import annotations

import socket
import tempfile
import threading
import time
from pathlib import Path
from typing import Generator

import pytest


def _has_playwright_browser() -> bool:
    try:
        import playwright  # noqa: F401
    except ImportError:
        return False
    cache = Path.home() / ".cache" / "ms-playwright"
    if not cache.exists():
        return False
    return any(p.name.startswith("chromium") for p in cache.iterdir())


pytestmark_e2e = pytest.mark.skipif(
    not _has_playwright_browser(),
    reason="playwright + chromium headless-shell not installed",
)


def _free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


@pytest.fixture(scope="module")
def isolated_state_dir() -> Generator[Path, None, None]:
    """Each module that needs the live server gets an isolated state dir.
    The MCPRegistry's DEFAULT_STATE_FILE is redirected here so E2E runs
    don't pollute the user's real on-disk state.
    """
    tmp = Path(tempfile.mkdtemp(prefix="reachy-e2e-state-"))
    yield tmp
    # Best-effort cleanup
    import shutil
    shutil.rmtree(tmp, ignore_errors=True)


@pytest.fixture(scope="module")
def live_server(isolated_state_dir):
    """Boot the FastAPI app on a free port in a daemon thread. Yields the base URL."""
    from _pytest.monkeypatch import MonkeyPatch
    from reachy_subconscious_expression_app.integrations import mcp_registry
    from reachy_subconscious_expression_app.webui import server
    from uvicorn import Config, Server

    mp = MonkeyPatch()
    mp.setattr(mcp_registry, "DEFAULT_STATE_FILE", isolated_state_dir / "mcp_state.json")

    port = _free_port()
    config = Config(app=server.app, host="127.0.0.1", port=port, log_level="warning", loop="asyncio")
    srv = Server(config)

    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()

    # Wait for the server to become reachable (up to 5 s)
    deadline = time.time() + 5.0
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                break
        except OSError:
            time.sleep(0.1)
    else:
        srv.should_exit = True
        raise RuntimeError(f"live server did not start on port {port}")

    yield f"http://127.0.0.1:{port}"

    srv.should_exit = True
    thread.join(timeout=2.0)
    mp.undo()


@pytest.fixture(scope="module")
def browser_context():
    """Module-scoped headless Chromium. We reuse one context across tests in a
    file for speed; each test gets a fresh page."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        context = browser.new_context()
        yield context
        context.close()
        browser.close()


@pytest.fixture
def page(browser_context):
    page = browser_context.new_page()
    yield page
    page.close()
