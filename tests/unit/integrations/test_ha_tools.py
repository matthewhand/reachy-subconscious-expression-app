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

from reachy_subconscious_expression_app.integrations import ha_client  # noqa: E402 (after pytest)

# external_tools is a flat directory; add it to the path so we can import
# each tool by its file stem (the same way the conv app's loader does).
EXT_TOOLS = Path(__file__).resolve().parents[3] / "external_tools"
sys.path.insert(0, str(EXT_TOOLS))


@pytest.fixture(autouse=True)
def _no_ha_dotenv(monkeypatch):
    """Unit tests must not pick up the robot's ~/.config/reachy/.env."""
    monkeypatch.setattr(ha_client, "_dotenv_get", lambda key: None)


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("HA_URL", "http://ha.example:8123")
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
        assert "ha.example:8123/api/states" in str(call_kwargs)
        # Bearer header
        _headers = call_kwargs.kwargs.get("headers") or call_kwargs.args[1] if len(call_kwargs.args) > 1 else {}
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
            _res = asyncio.run(HomeAssistantCallService()(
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
        from reachy_subconscious_expression_app.integrations import ha_client
        assert hasattr(ha_client, "ha_url")
        assert hasattr(ha_client, "ha_token")
        assert hasattr(ha_client, "ha_get")
        assert hasattr(ha_client, "ha_post")

    def test_ha_url_normalises_trailing_slash(self, monkeypatch):
        monkeypatch.setenv("HA_URL", "http://ha.example:8123/")
        from reachy_subconscious_expression_app.integrations import ha_client
        importlib.reload(ha_client)
        # url() returns base without trailing slash, and ensures /api suffix logic is at call sites
        assert ha_client.ha_url() == "http://ha.example:8123"


# ---- ha_client direct error/edge envelope (hardening 2026-06-16) -----------
# The conv tools + guard light-alarm (M98) all depend on ha_client's
# {ok, error, hint} envelope when HA is misconfigured / offline / errors /
# returns non-JSON. These pin that contract directly (the tool-level tests
# above only exercise the happy path + a couple of error cases).

def _resp(status=200, json_data=None, text="", content_type="application/json",
          json_raises=False):
    m = MagicMock()
    m.status_code = status
    m.text = text
    m.headers = {"content-type": content_type}
    if json_raises:
        m.json.side_effect = ValueError("not json")
    else:
        m.json.return_value = json_data if json_data is not None else {}
    m.raise_for_status = MagicMock()
    if status >= 400:
        from httpx import HTTPStatusError, Request, Response
        m.raise_for_status.side_effect = HTTPStatusError(
            "err", request=Request("GET", "http://x"),
            response=Response(status))
    return m


class TestHaClientErrorEnvelope:
    def test_ha_url_strips_trailing_slash(self, monkeypatch):
        monkeypatch.setenv("HA_URL", "http://h:8123/")
        assert ha_client.ha_url() == "http://h:8123"

    def test_ha_url_none_when_unset(self, monkeypatch):
        monkeypatch.delenv("HA_URL", raising=False)
        assert ha_client.ha_url() is None

    def test_ensure_env_missing_url(self, monkeypatch):
        monkeypatch.delenv("HA_URL", raising=False)
        monkeypatch.setenv("HA_TOKEN", "t")
        url, err = ha_client._ensure_env()
        assert url is None and err["ok"] is False and "HA_URL" in err["error"]

    def test_ensure_env_missing_token(self, monkeypatch):
        monkeypatch.setenv("HA_URL", "http://h:8123")
        monkeypatch.delenv("HA_TOKEN", raising=False)
        url, err = ha_client._ensure_env()
        assert url is None and err["ok"] is False and "HA_TOKEN" in err["error"]

    @pytest.mark.parametrize("code,needle", [
        (401, "bad bearer token"), (403, "permission"),
        (404, "doesn't exist"), (400, "rejected the body"),
        (503, "HA itself failed"), (418, "HTTP 418"),
    ])
    def test_hint_for_status(self, code, needle):
        assert needle in ha_client._hint_for_status(code)

    def test_ha_get_not_configured(self, monkeypatch):
        monkeypatch.delenv("HA_URL", raising=False)
        out = ha_client.ha_get("/api/states")
        assert out["ok"] is False and "HA_URL" in out["error"]

    def test_ha_get_network_error(self, env):
        with patch("httpx.get", side_effect=ConnectionError("down")):
            out = ha_client.ha_get("/api/x")
        assert out["ok"] is False and "network error" in out["error"]

    def test_ha_get_http_error_includes_hint(self, env):
        with patch("httpx.get", return_value=_resp(404)):
            out = ha_client.ha_get("/api/x")
        assert out["ok"] is False and out.get("hint")

    def test_ha_get_non_json_falls_back_to_text(self, env):
        with patch("httpx.get", return_value=_resp(200, json_raises=True, text="plain")):
            out = ha_client.ha_get("/api/x")
        assert out == {"ok": True, "data": "plain"}

    def test_ha_post_not_configured(self, monkeypatch):
        monkeypatch.delenv("HA_URL", raising=False)
        out = ha_client.ha_post("/api/services/light/turn_on", {"entity_id": "all"})
        assert out["ok"] is False

    def test_ha_post_network_error(self, env):
        with patch("httpx.post", side_effect=TimeoutError("slow")):
            out = ha_client.ha_post("/api/x", {})
        assert out["ok"] is False and "network error" in out["error"]

    def test_ha_post_http_error_includes_hint(self, env):
        with patch("httpx.post", return_value=_resp(500)):
            out = ha_client.ha_post("/api/x", {})
        assert out["ok"] is False and "HA itself failed" in out["hint"]

    def test_ha_post_json_content_type(self, env):
        with patch("httpx.post", return_value=_resp(200, json_data={"r": 1})):
            out = ha_client.ha_post("/api/x", {})
        assert out == {"ok": True, "data": {"r": 1}}

    def test_ha_post_json_parse_fail_falls_back_to_text(self, env):
        with patch("httpx.post",
                   return_value=_resp(200, json_raises=True, text="tmpl")):
            out = ha_client.ha_post("/api/x", {})
        assert out == {"ok": True, "data": "tmpl"}

    def test_ha_post_text_content_type(self, env):
        with patch("httpx.post",
                   return_value=_resp(200, text="rendered", content_type="text/plain")):
            out = ha_client.ha_post("/api/x", {})
        assert out == {"ok": True, "data": "rendered"}

    def test_get_states_delegates_to_api_states(self, env):
        with patch("httpx.get", return_value=_resp(200, json_data=[{"e": 1}])) as g:
            out = ha_client.get_states()
        assert out["ok"] is True and "/api/states" in str(g.call_args)

    def test_call_service_builds_path_and_posts(self, env):
        with patch("httpx.post", return_value=_resp(200, json_data=[])) as pp:
            out = ha_client.call_service("light", "turn_on", {"entity_id": "all"})
        assert out["ok"] is True and "/api/services/light/turn_on" in str(pp.call_args)
