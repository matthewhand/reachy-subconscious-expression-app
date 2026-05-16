"""M30 — TDD contract tests for the three Home Assistant tools.

These tests are written BEFORE the tool implementations exist. They define:
  - the conv-app Tool subclass contract (name, description, parameters_schema)
  - the request shape sent to HA (URL, headers, body)
  - the response shape returned to the LLM
  - graceful failure when env vars / network are missing

The tools never open ReachyMini, never touch the motor lock — they're pure
network shims. Safe to TDD with httpx mocks.
"""

from __future__ import annotations

import asyncio
import importlib
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# external_tools is a flat directory; add it to the path so we can import
# each tool by its file stem (the same way the conv app's loader does).
EXT_TOOLS = Path(__file__).resolve().parent.parent / "external_tools"
sys.path.insert(0, str(EXT_TOOLS))


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("HA_URL", "http://10.0.0.111:8123")
    monkeypatch.setenv("HA_TOKEN", "test-bearer-token")


def _fake_deps():
    deps = MagicMock()
    deps.reachy_mini = MagicMock()
    deps.movement_manager = MagicMock()
    return deps


def _mock_response(status_code: int = 200, json_data=None, text: str = ""):
    m = MagicMock()
    m.status_code = status_code
    m.json.return_value = json_data if json_data is not None else {}
    m.text = text
    m.raise_for_status = MagicMock()
    if status_code >= 400:
        from httpx import HTTPStatusError, Request, Response
        m.raise_for_status.side_effect = HTTPStatusError(
            "err",
            request=Request("GET", "http://x"),
            response=Response(status_code),
        )
    return m


# ---- home_assistant_get_states -------------------------------------------

class TestGetStates:
    def test_tool_metadata(self, env):
        from home_assistant_get_states import HomeAssistantGetStates
        t = HomeAssistantGetStates()
        assert t.name == "home_assistant_get_states"
        assert "state" in t.description.lower()
        assert t.parameters_schema["type"] == "object"

    def test_no_filter_returns_all_entities(self, env):
        from home_assistant_get_states import HomeAssistantGetStates
        sample = [
            {"entity_id": "light.kitchen", "state": "on"},
            {"entity_id": "switch.fan", "state": "off"},
        ]
        with patch("httpx.get", return_value=_mock_response(200, sample)) as mock_get:
            res = asyncio.run(HomeAssistantGetStates()(_fake_deps()))

        assert res["ok"] is True
        assert res["entities"] == sample
        # Auth header present + correct URL
        assert mock_get.called
        call_kwargs = mock_get.call_args
        assert "10.0.0.111:8123/api/states" in str(call_kwargs)
        # Bearer header
        headers = call_kwargs.kwargs.get("headers") or call_kwargs.args[1] if len(call_kwargs.args) > 1 else {}
        # accept either kw or pos; we just need to find it somewhere
        all_str = str(call_kwargs)
        assert "Bearer test-bearer-token" in all_str

    def test_filter_by_entity_prefix(self, env):
        from home_assistant_get_states import HomeAssistantGetStates
        sample = [
            {"entity_id": "light.kitchen", "state": "on"},
            {"entity_id": "light.bedroom", "state": "off"},
            {"entity_id": "switch.fan", "state": "off"},
        ]
        with patch("httpx.get", return_value=_mock_response(200, sample)):
            res = asyncio.run(HomeAssistantGetStates()(_fake_deps(), entity_filter="light."))

        assert res["ok"] is True
        names = [e["entity_id"] for e in res["entities"]]
        assert "light.kitchen" in names and "light.bedroom" in names
        assert "switch.fan" not in names
        assert res["count"] == 2

    def test_missing_env_returns_error_not_crash(self, monkeypatch):
        monkeypatch.delenv("HA_URL", raising=False)
        monkeypatch.delenv("HA_TOKEN", raising=False)
        from home_assistant_get_states import HomeAssistantGetStates
        res = asyncio.run(HomeAssistantGetStates()(_fake_deps()))
        assert res["ok"] is False
        assert "HA_URL" in res["error"] or "HA_TOKEN" in res["error"]

    def test_http_error_returns_friendly_dict(self, env):
        from home_assistant_get_states import HomeAssistantGetStates
        with patch("httpx.get", return_value=_mock_response(401)):
            res = asyncio.run(HomeAssistantGetStates()(_fake_deps()))
        assert res["ok"] is False
        assert "401" in res["error"] or "auth" in res["error"].lower() or "error" in res

    def test_network_error_returns_friendly_dict(self, env):
        from home_assistant_get_states import HomeAssistantGetStates
        with patch("httpx.get", side_effect=ConnectionError("nope")):
            res = asyncio.run(HomeAssistantGetStates()(_fake_deps()))
        assert res["ok"] is False
        assert "error" in res


# ---- home_assistant_call_service -----------------------------------------

class TestCallService:
    def test_tool_metadata(self, env):
        from home_assistant_call_service import HomeAssistantCallService
        t = HomeAssistantCallService()
        assert t.name == "home_assistant_call_service"
        sch = t.parameters_schema
        assert "domain" in sch["properties"]
        assert "service" in sch["properties"]
        assert "domain" in sch["required"]
        assert "service" in sch["required"]

    def test_basic_call(self, env):
        from home_assistant_call_service import HomeAssistantCallService
        with patch("httpx.post", return_value=_mock_response(200, [])) as mock_post:
            res = asyncio.run(HomeAssistantCallService()(
                _fake_deps(), domain="light", service="turn_on", entity_id="light.kitchen",
            ))
        assert res["ok"] is True
        # URL should be /api/services/light/turn_on
        assert "/api/services/light/turn_on" in str(mock_post.call_args)
        # Body should contain entity_id
        body = mock_post.call_args.kwargs.get("json") or mock_post.call_args[1].get("json", {})
        assert body == {"entity_id": "light.kitchen"} or body.get("entity_id") == "light.kitchen"

    def test_with_extra_service_data(self, env):
        from home_assistant_call_service import HomeAssistantCallService
        with patch("httpx.post", return_value=_mock_response(200, [])) as mock_post:
            res = asyncio.run(HomeAssistantCallService()(
                _fake_deps(),
                domain="light", service="turn_on", entity_id="light.kitchen",
                service_data={"brightness": 200, "color_name": "blue"},
            ))
        body = mock_post.call_args.kwargs.get("json")
        assert body.get("entity_id") == "light.kitchen"
        assert body.get("brightness") == 200
        assert body.get("color_name") == "blue"

    def test_rejects_empty_domain(self, env):
        from home_assistant_call_service import HomeAssistantCallService
        res = asyncio.run(HomeAssistantCallService()(_fake_deps(), domain="", service="turn_on"))
        assert res["ok"] is False

    def test_rejects_empty_service(self, env):
        from home_assistant_call_service import HomeAssistantCallService
        res = asyncio.run(HomeAssistantCallService()(_fake_deps(), domain="light", service=""))
        assert res["ok"] is False

    def test_no_entity_id_is_allowed(self, env):
        """Some service calls (e.g. notify.html5) don't take entity_id."""
        from home_assistant_call_service import HomeAssistantCallService
        with patch("httpx.post", return_value=_mock_response(200, [])):
            res = asyncio.run(HomeAssistantCallService()(
                _fake_deps(), domain="notify", service="html5",
                service_data={"message": "hi"},
            ))
        assert res["ok"] is True


# ---- home_assistant_render_template ---------------------------------------

class TestRenderTemplate:
    def test_tool_metadata(self, env):
        from home_assistant_render_template import HomeAssistantRenderTemplate
        t = HomeAssistantRenderTemplate()
        assert t.name == "home_assistant_render_template"
        assert "template" in t.parameters_schema["properties"]
        assert "template" in t.parameters_schema["required"]

    def test_render_basic_template(self, env):
        from home_assistant_render_template import HomeAssistantRenderTemplate
        rendered = "5 lights on"
        with patch("httpx.post", return_value=_mock_response(200, text=rendered)):
            res = asyncio.run(HomeAssistantRenderTemplate()(
                _fake_deps(),
                template="{{ states.light | selectattr('state', 'eq', 'on') | list | count }} lights on",
            ))
        assert res["ok"] is True
        assert res["rendered"] == "5 lights on"

    def test_empty_template_rejected(self, env):
        from home_assistant_render_template import HomeAssistantRenderTemplate
        res = asyncio.run(HomeAssistantRenderTemplate()(_fake_deps(), template=""))
        assert res["ok"] is False

    def test_template_body_format(self, env):
        from home_assistant_render_template import HomeAssistantRenderTemplate
        with patch("httpx.post", return_value=_mock_response(200, text="OK")) as mock_post:
            asyncio.run(HomeAssistantRenderTemplate()(_fake_deps(), template="hello"))
        body = mock_post.call_args.kwargs.get("json")
        assert body == {"template": "hello"}


# ---- shared infra: env reader / http helper ------------------------------

class TestHaToolShared:
    def test_helper_module_exists(self):
        """The three tools share a small helper module for HA auth + URL."""
        from reachy_subconscious_expression_app import ha_client
        assert hasattr(ha_client, "ha_url")
        assert hasattr(ha_client, "ha_token")
        assert hasattr(ha_client, "ha_get")
        assert hasattr(ha_client, "ha_post")

    def test_ha_url_normalises_trailing_slash(self, monkeypatch):
        monkeypatch.setenv("HA_URL", "http://10.0.0.111:8123/")
        from reachy_subconscious_expression_app import ha_client
        importlib.reload(ha_client)
        # url() returns base without trailing slash, and ensures /api suffix logic is at call sites
        assert ha_client.ha_url() == "http://10.0.0.111:8123"
