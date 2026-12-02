"""The demo serves existing templates with isolated, synthetic robot state."""

from __future__ import annotations

import builtins
from html.parser import HTMLParser
import importlib.util
import os
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import urljoin, urlsplit

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.webui import __main__ as cli, demo


@pytest.fixture
def client():
    with TestClient(demo.create_app()) as client:
        yield client


@pytest.mark.parametrize("flag", ["--demo", "REACHY_DEMO"])
def test_cli_selects_demo_before_live_setup(flag, monkeypatch):
    argv = ["webui"]
    monkeypatch.delenv("REACHY_DEMO", raising=False)
    if flag == "--demo":
        argv.append(flag)
    else:
        monkeypatch.setenv(flag, "yes")
    monkeypatch.setattr(cli.sys, "argv", argv)
    monkeypatch.setenv("WEBUI_HOST", "0.0.0.0")
    monkeypatch.setenv("WEBUI_PORT", "invalid for the live WebUI")

    real_import = builtins.__import__

    def guard_import(name, *args, **kwargs):
        assert name != "reachy_subconscious_expression_app.main"
        assert name not in {"auth", "server", "live_contracts"}
        return real_import(name, *args, **kwargs)

    run = Mock()
    monkeypatch.setattr(builtins, "__import__", guard_import)
    monkeypatch.setattr(cli.uvicorn, "run", run)
    assert cli.main() == 0
    run.assert_called_once_with(
        "reachy_subconscious_expression_app.webui.demo:create_app",
        factory=True, host="127.0.0.1", port=8082, reload=False,
        workers=1, log_level="info",
    )


def test_live_server_refuses_demo_environment(monkeypatch):
    monkeypatch.setenv("REACHY_DEMO", "1")
    spec = importlib.util.spec_from_file_location(
        "demo_guard_test", Path(demo.__file__).with_name("server.py"),
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with pytest.raises(RuntimeError, match="REACHY_DEMO requires the standalone launcher"):
        spec.loader.exec_module(module)


@pytest.mark.parametrize("path", ["/", "/glance", "/settings", "/lab", "/lab/deck",
                                 "/lab/rhythm", "/lab/copilot", "/lab/moodpad"])
def test_pages_are_labelled_as_mocked(client, path):
    response = client.get(path)
    assert response.status_code == 200
    assert 'data-testid="demo-banner"' in response.text
    assert "mocked robot, no hardware" in response.text


def test_preview_navigation_stays_within_the_demo(client):
    class Links(HTMLParser):
        def __init__(self):
            super().__init__()
            self.hrefs = set()

        def handle_starttag(self, tag, attrs):
            href = dict(attrs).get("href")
            if tag == "a" and href:
                self.hrefs.add(href)

    pages = ["/glance", "/diary", "/settings", "/lab", "/lab/deck",
             "/lab/rhythm", "/lab/copilot", "/lab/moodpad"]
    destinations = set()
    for page in pages:
        response = client.get(page)
        response.raise_for_status()
        links = Links()
        links.feed(response.text)
        page_url = str(response.url)
        origin = urlsplit(page_url)
        for href in links.hrefs:
            url = urlsplit(urljoin(page_url, href))
            if (url.scheme, url.netloc) == (origin.scheme, origin.netloc):
                destinations.add(url.path)

    assert {"/glance", "/lab", "/settings"} <= destinations
    for destination in sorted(destinations):
        assert client.get(destination).is_success, destination


@pytest.mark.parametrize(("page", "visible", "absent"), [
    ("/settings", "power-save", ("night-volume-save", "quiet-enable", "vision-llm-unconfigured")),
    ("/glance?mode=puppet", "demo-puppet-preview", ("puppet-reset-head", "puppet-stand", "puppet-tts-play")),
    ("/lab/moodpad", "lab-moodpad-play", ("lab-moodpad-play-robot",)),
    ("/lab/rhythm", "lab-rhythm-copy-json", ("lab-rhythm-apply",)),
    ("/lab/deck", "lab-deck-estop", ("lab-deck-reset-head",)),
])
def test_preview_controls(client, page, visible, absent):
    html = client.get(page).text
    assert f'data-testid="{visible}"' in html
    for item in absent:
        assert f'data-testid="{item}"' not in html


def test_inherited_paths_and_credentials_are_ignored(tmp_path, monkeypatch):
    sentinel = b"unique-live-content"
    config = tmp_path / "config"
    config.mkdir()
    files = {}
    for var in (
        "REACHY_GUARDIAN_STATE_FILE", "REACHY_GUARDIAN_REQUEST_FILE",
        "REACHY_CAMERA_FRAME_FILE", "REACHY_ENV_FILE",
    ):
        path = config / var.lower()
        path.write_bytes(sentinel)
        files[var] = path
        monkeypatch.setenv(var, str(path))
    for var in ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "REACHY_DEMO_DIR"):
        monkeypatch.setenv(var, str(config))
    monkeypatch.setenv("REACHY_TOKEN", "unique-live-content")
    monkeypatch.setenv("REACHY_AUTH_MODE", "enforce")
    monkeypatch.setenv("REACHY_INTEGRATIONS_DISABLED", "0")
    original_open = Path.open

    def guard_open(path, *args, **kwargs):
        assert not path.is_relative_to(config)
        return original_open(path, *args, **kwargs)

    with monkeypatch.context() as guarded:
        guarded.setattr(Path, "open", guard_open)
        with TestClient(demo.create_app()) as preview:
            assert preview.post("/sleep").json() == {"ok": True, "demo": True}
            assert preview.get("/state").json()["guardian"]["state"] == "SLEEPING"
            for path in ("/glance", "/settings", "/camera/latest.jpg"):
                response = preview.get(path)
                assert response.is_success
                assert sentinel not in response.content
    assert {p.name for p in config.iterdir()} == {p.name for p in files.values()}
    for var, path in files.items():
        assert path.read_bytes() == sentinel
        assert os.environ[var] == str(path)
    assert os.environ["REACHY_AUTH_MODE"] == "enforce"


@pytest.mark.parametrize("path", [
    "/credentials/set", "/settings/vision_llm/test", "/control/nudge",
    "/voice/preview", "/simulate/text", "/api/debug/force-awake",
])
def test_live_side_effect_routes_are_unavailable(client, path):
    response = client.post(path, json={"enabled": True})
    assert response.status_code in (404, 405)


def test_demo_apps_do_not_share_control_state(client):
    assert client.post("/sleep").json() == {"ok": True, "demo": True}
    assert client.get("/state").json()["guardian"]["state"] == "SLEEPING"
    with TestClient(demo.create_app()) as fresh:
        assert fresh.get("/state").json()["mode"] == "statue"


def test_demo_mode_changes_use_the_mock_websocket(client):
    with client.websocket_connect("/ws/state") as ws:
        assert ws.receive_json()["mode"] == "statue"
        assert client.post("/guard/enter").json()["demo"]
        assert ws.receive_json()["guardian"]["guard_mode_engaged"]
        assert client.post("/wake", data={"pad_view": "animated"}).json()["demo"]
        assert ws.receive_json()["mode"] == "animated"
        assert client.post("/wake", data={"conversation": "true"}).json()["demo"]
        assert ws.receive_json()["conscious"]["alive"]
        assert client.post("/control/terminate_conversation").json()["demo"]
        assert not ws.receive_json()["conscious"]["alive"]


def test_demo_estop_stays_latched_until_reenabled(client):
    assert client.post("/control/terminate_motors").json()["ok"]
    assert client.get("/state").json()["guardian"]["motor_estop"]
    assert client.post("/wake").status_code == 409
    assert client.post("/guard/enter").status_code == 409
    assert client.post("/control/enable_motors").json()["ok"]
    assert client.get("/state").json()["mode"] == "sleep"
    assert client.post("/wake").json()["ok"]


def test_camera_serves_bundled_stills_only(client):
    active = client.get("/camera/latest.jpg")
    assert active.headers["content-type"] == "image/jpeg"
    assert active.content == (demo.POSTERS / "active.jpg").read_bytes()
    assert client.get("/guard/stream").status_code == 403
    client.post("/guard/enter")
    assert client.get("/guard/stream").content == (demo.POSTERS / "guard.jpg").read_bytes()
    assert client.post("/camera/stream", json={"enabled": False}).json()["demo"]
    assert client.get("/camera/latest.jpg").status_code == 403


def test_volume_and_settings_controls_are_mocked(client):
    assert client.post("/audio/volume", json={"volume_pct": 200}).status_code == 422
    assert client.post("/audio/volume", json={"volume_pct": 0}).json()["demo"]
    assert client.get("/audio/volume").json()["speakers_muted"]
    assert client.post("/power", json={"override": "battery"}).json()["demo"]
    assert client.get("/power").json()["override"] == "battery"
