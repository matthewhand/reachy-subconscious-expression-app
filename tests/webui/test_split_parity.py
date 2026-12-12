"""Split navigation must retain a path to every existing WebUI page.

Render the new shells in-process, never follow a link into a hardware-backed
view. Browser tests separately cover CSS visibility, interaction and requests.
"""

from __future__ import annotations

from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.webui import server
from reachy_subconscious_expression_app.webui.routers.split import PAGES

ADMIN = {"/agents", "/mcp_bridges", "/credentials"}
ALIASES = {
    "/overview": "/glance",
    "/guard": "/glance?mode=guard",
    "/express": "/glance?mode=puppet",
    "/motors": "/glance?mode=puppet",
    "/behaviours": "/settings",
}
SPLIT = set(PAGES) | {
    f"{root}/{section}" for root, sections in PAGES.items() for section in sections
}


class Links(HTMLParser):
    """Count rendered anchors, excluding dormant templates and hidden links."""

    def __init__(self):
        super().__init__()
        self.hrefs = set()
        self.in_template = 0

    def handle_starttag(self, tag, attrs):
        if tag == "template":
            self.in_template += 1
        if tag != "a" or self.in_template:
            return
        data = dict(attrs)
        if "hidden" in data or data.get("aria-hidden") == "true" or "inert" in data:
            return
        href = data.get("href")
        if href and not href.startswith("#"):
            self.hrefs.add(href)

    def handle_endtag(self, tag):
        if tag == "template":
            self.in_template -= 1


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("REACHY_AUTH_MODE", "enforce")
    monkeypatch.setenv("REACHY_TOKEN", "fixture-family")
    monkeypatch.setenv("REACHY_ADMIN_TOKEN", "fixture-admin")
    # Avoid the loopback privilege shortcut.
    return TestClient(server.app, client=("viewer.invalid", 12345), follow_redirects=False)


@pytest.mark.parametrize("role", ["family", "admin"])
def test_reachable_split_and_classic_pages(client, role):
    """Discover from the front door so a linked submenu cannot be orphaned."""
    client.headers["Authorization"] = f"Bearer fixture-{role}"
    routes = {
        r.path: r for r in server.app.routes if "GET" in getattr(r, "methods", ())
    }
    classic = {
        path for path, route in routes.items()
        if getattr(route, "response_class", None) == HTMLResponse and "webui" in route.tags
    } - SPLIT - set(ALIASES) - {"/", "/workbench", "/services"}
    # Keep the original Settings registry as a lower bound if a route disappears.
    classic.update(f"/{slug}" for slug in server.SETTINGS_SLUGS)
    classic.update({"/glance", "/workspace", "/diary", "/schedule", "/health/panel", "/status",
                    "/lab", "/lab/deck", "/lab/rhythm", "/lab/moodpad", "/lab/copilot"})
    assert routes["/services"].endpoint is routes["/status"].endpoint

    seen = {}
    todo = {"/companion"}
    while todo:
        source = todo.pop()
        page = client.get(source)
        assert page.status_code == 200, source
        parser = Links()
        parser.feed(page.text)
        seen[source] = parser.hrefs
        for href in parser.hrefs:
            url = urlsplit(href)
            assert not url.scheme and not url.netloc and url.path in routes, (source, href)
            assert "token" not in parse_qs(url.query, keep_blank_values=True), (source, href)
            if url.path in SPLIT and url.path not in seen:
                todo.add(url.path)

    assert SPLIT == seen.keys()
    targets = {urlsplit(href).path for links in seen.values() for href in links}
    required = classic if role == "admin" else classic - ADMIN
    assert not required - targets, f"Missing classic links for {role}: {required - targets}"
    if role == "family":
        assert not targets & ADMIN
        for path in ADMIN:
            assert client.get(path).status_code == 401, path
    assert "/settings#guard-gallery-browser" in seen["/companion/watch"]
    # The default compact kiosk hides Puppet, the wake pad and Guard tools.
    # Require the full view when the link explicitly promises these features.
    modes = {"watch": "guard", "direct": "puppet", "talk": "active", "rest": "sleep"}
    for room, mode in modes.items():
        queries = [
            parse_qs(urlsplit(href).query) for href in seen[f"/companion/{room}"]
            if urlsplit(href).path == "/glance"
        ]
        assert {"mode": [mode], "density": ["operate"]} in queries, room
    assert "/express?density=operate" in seen["/workbench/operations/settings"]


@pytest.mark.parametrize("source,target", ALIASES.items())
def test_classic_bookmarks_still_pin_the_original_view(client, source, target):
    client.headers["Authorization"] = "Bearer fixture-family"
    response = client.get(source, params={"density": "operate"})
    assert response.is_redirect
    location = urlsplit(response.headers["location"])
    expected = urlsplit(target)
    assert location.path == expected.path
    assert parse_qs(location.query) == {**parse_qs(expected.query), "density": ["operate"]}
