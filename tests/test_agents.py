"""M34 — tests for the pluggable agent backend, Hermes client, and
completion handler. No live Hermes server required; httpx is stubbed."""

from __future__ import annotations

import json
import time

import pytest

from reachy_subconscious_expression_app.agents import (
    AgentEvent, AgentRunHandle, NoAgent, TERMINAL_EVENT_TYPES,
)
from reachy_subconscious_expression_app.agents.hermes import (
    HERMES_KEY_ENV, HERMES_URL_ENV, HermesAgent, hermes_url, hermes_key,
)
from reachy_subconscious_expression_app.agents import registry as ag_reg


# ---- NoAgent --------------------------------------------------------------


def test_none_agent_is_always_configured():
    assert NoAgent().is_configured() is True


@pytest.mark.asyncio
async def test_none_agent_submit_raises():
    with pytest.raises(RuntimeError, match="agent 'none'"):
        await NoAgent().submit(input="x")


# ---- HermesAgent: configuration -----------------------------------------


def test_hermes_unconfigured_without_url(monkeypatch):
    monkeypatch.delenv(HERMES_URL_ENV, raising=False)
    monkeypatch.delenv(HERMES_KEY_ENV, raising=False)
    assert HermesAgent().is_configured() is False


def test_hermes_configured_with_url_only_no_key(monkeypatch):
    """User explicitly wants to prove integration without auth."""
    monkeypatch.setenv(HERMES_URL_ENV, "http://10.0.0.30")
    monkeypatch.delenv(HERMES_KEY_ENV, raising=False)
    assert HermesAgent().is_configured() is True


def test_hermes_url_strips_trailing_slash(monkeypatch):
    monkeypatch.setenv(HERMES_URL_ENV, "http://10.0.0.30/")
    assert hermes_url() == "http://10.0.0.30"


def test_hermes_key_optional(monkeypatch):
    monkeypatch.delenv(HERMES_KEY_ENV, raising=False)
    assert hermes_key() is None
    monkeypatch.setenv(HERMES_KEY_ENV, "secret")
    assert hermes_key() == "secret"


def test_hermes_headers_no_auth_when_key_missing(monkeypatch):
    monkeypatch.setenv(HERMES_URL_ENV, "http://10.0.0.30")
    monkeypatch.delenv(HERMES_KEY_ENV, raising=False)
    h = HermesAgent()._headers()
    assert "Authorization" not in h
    assert h["Content-Type"] == "application/json"


def test_hermes_headers_bearer_when_key_present(monkeypatch):
    monkeypatch.setenv(HERMES_URL_ENV, "http://10.0.0.30")
    monkeypatch.setenv(HERMES_KEY_ENV, "k1")
    h = HermesAgent()._headers()
    assert h["Authorization"] == "Bearer k1"


# ---- HermesAgent: submit + final via stubbed httpx ----------------------


class _FakeResp:
    def __init__(self, status=200, json_body=None):
        self.status_code = status
        self._body = json_body or {}
        self.text = json.dumps(self._body)

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    async def aread(self):
        return self.text.encode()


class _FakeClient:
    """Captures requests; returns scripted responses."""
    last_post = None
    last_get = None
    submit_response: dict = {"run_id": "abc-123", "status": "running"}
    final_response: dict = {"run_id": "abc-123", "status": "completed",
                            "output": "the answer is 42"}

    def __init__(self, **kw):
        self.kw = kw

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return None

    async def post(self, url, headers=None, json=None):
        _FakeClient.last_post = {"url": url, "headers": headers, "json": json}
        return _FakeResp(200, self.submit_response)

    async def get(self, url, headers=None):
        _FakeClient.last_get = {"url": url, "headers": headers}
        return _FakeResp(200, self.final_response)


@pytest.fixture
def stubbed_httpx(monkeypatch):
    """Patch httpx.AsyncClient with our fake. Returns _FakeClient class so
    tests can mutate scripted responses."""
    import httpx
    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)
    return _FakeClient


@pytest.mark.asyncio
async def test_hermes_submit_returns_run_handle(monkeypatch, stubbed_httpx):
    monkeypatch.setenv(HERMES_URL_ENV, "http://10.0.0.30")
    handle = await HermesAgent().submit(input="hello")
    assert handle.run_id == "abc-123"
    assert handle.agent_name == "hermes"
    assert stubbed_httpx.last_post["url"].endswith("/v1/runs")
    assert stubbed_httpx.last_post["json"] == {"input": "hello"}


@pytest.mark.asyncio
async def test_hermes_submit_includes_session_id(monkeypatch, stubbed_httpx):
    monkeypatch.setenv(HERMES_URL_ENV, "http://10.0.0.30")
    await HermesAgent().submit(input="x", session_id="sess-9")
    assert stubbed_httpx.last_post["json"]["session_id"] == "sess-9"


@pytest.mark.asyncio
async def test_hermes_submit_unconfigured_raises(monkeypatch):
    monkeypatch.delenv(HERMES_URL_ENV, raising=False)
    with pytest.raises(RuntimeError, match="HERMES_URL"):
        await HermesAgent().submit(input="x")


@pytest.mark.asyncio
async def test_hermes_final_authoritative(monkeypatch, stubbed_httpx):
    monkeypatch.setenv(HERMES_URL_ENV, "http://10.0.0.30")
    final = await HermesAgent().final("abc-123")
    assert final["status"] == "completed"
    assert final["output"] == "the answer is 42"
    assert stubbed_httpx.last_get["url"].endswith("/v1/runs/abc-123")


# ---- SSE parser ----------------------------------------------------------


@pytest.mark.asyncio
async def test_sse_parser_parses_named_event_with_json_data():
    from reachy_subconscious_expression_app.agents.hermes import _parse_sse

    async def lines():
        yield "event: hermes.tool.progress\r\n"
        yield 'data: {"tool":"search","progress":0.5}\r\n'
        yield "\r\n"
        yield "event: completed\r\n"
        yield 'data: {"output":"done"}\r\n'
        yield "\r\n"

    events = []
    async for e in _parse_sse(lines()):
        events.append(e)
    assert len(events) == 2
    assert events[0].event_type == "hermes.tool.progress"
    assert events[0].data == {"tool": "search", "progress": 0.5}
    assert events[1].event_type == "completed"
    assert events[1].event_type in TERMINAL_EVENT_TYPES


@pytest.mark.asyncio
async def test_sse_parser_ignores_comments_and_unknown_fields():
    from reachy_subconscious_expression_app.agents.hermes import _parse_sse

    async def lines():
        yield ": heartbeat\r\n"
        yield "retry: 1000\r\n"
        yield "id: abc-1\r\n"
        yield "event: agent:start\r\n"
        yield "data: {}\r\n"
        yield "\r\n"

    events = []
    async for e in _parse_sse(lines()):
        events.append(e)
    assert len(events) == 1
    assert events[0].event_type == "agent:start"


@pytest.mark.asyncio
async def test_sse_parser_handles_non_json_data():
    """A `data:` line that isn't JSON ends up as {"raw": "..."}."""
    from reachy_subconscious_expression_app.agents.hermes import _parse_sse

    async def lines():
        yield "event: gateway:startup\r\n"
        yield "data: not-json content\r\n"
        yield "\r\n"

    events = [e async for e in _parse_sse(lines())]
    assert events[0].data == {"raw": "not-json content"}


# ---- registry ------------------------------------------------------------


@pytest.fixture
def isolated_agent_state(monkeypatch, tmp_path):
    monkeypatch.setattr(ag_reg, "DEFAULT_STATE_FILE", tmp_path / "agent.json")
    return tmp_path / "agent.json"


def test_registry_lists_all_agents(isolated_agent_state, monkeypatch):
    monkeypatch.delenv(HERMES_URL_ENV, raising=False)
    rows = ag_reg.list_agents()
    names = [r["name"] for r in rows]
    assert "none" in names
    assert "hermes" in names


def test_unconfigured_hermes_default_disabled(isolated_agent_state, monkeypatch):
    monkeypatch.delenv(HERMES_URL_ENV, raising=False)
    rows = {r["name"]: r for r in ag_reg.list_agents()}
    assert rows["hermes"]["configured"] is False
    assert rows["hermes"]["enabled"] is False


def test_configured_hermes_default_enabled(isolated_agent_state, monkeypatch):
    """User rule: configuration implies the feature is on by default."""
    monkeypatch.setenv(HERMES_URL_ENV, "http://10.0.0.30")
    rows = {r["name"]: r for r in ag_reg.list_agents()}
    assert rows["hermes"]["configured"] is True
    assert rows["hermes"]["enabled"] is True


def test_user_can_disable_configured_agent(isolated_agent_state, monkeypatch):
    """User rule: even if configured, user can disable in the UI."""
    monkeypatch.setenv(HERMES_URL_ENV, "http://10.0.0.30")
    ag_reg.set_enabled("hermes", False)
    rows = {r["name"]: r for r in ag_reg.list_agents()}
    assert rows["hermes"]["enabled"] is False


def test_user_can_select_unconfigured_agent(isolated_agent_state, monkeypatch):
    """User rule: an unconfigured agent CAN be selected to prove UI wiring."""
    monkeypatch.delenv(HERMES_URL_ENV, raising=False)
    assert ag_reg.set_selected("hermes") is True
    rows = {r["name"]: r for r in ag_reg.list_agents()}
    assert rows["hermes"]["selected"] is True


def test_set_enabled_unknown_returns_false(isolated_agent_state):
    assert ag_reg.set_enabled("notreal", True) is False


def test_selected_agent_picks_hermes_when_configured(isolated_agent_state, monkeypatch):
    monkeypatch.setenv(HERMES_URL_ENV, "http://10.0.0.30")
    sel = ag_reg.selected_agent()
    assert sel.name == "hermes"


def test_selected_agent_falls_back_to_none_when_nothing_configured(isolated_agent_state, monkeypatch):
    monkeypatch.delenv(HERMES_URL_ENV, raising=False)
    sel = ag_reg.selected_agent()
    assert sel.name == "none"


# ---- completion handler -------------------------------------------------


class _FakeAgent:
    name = "fake"
    final_status = "completed"
    final_output = "the moon is up"
    sse_events: list[AgentEvent] = []

    def is_configured(self): return True

    async def submit(self, *, input, session_id=None):
        return AgentRunHandle(run_id="r1", agent_name="fake", submitted_at=time.time())

    async def events(self, run_id):
        for e in self.sse_events:
            yield e

    async def final(self, run_id):
        return {"run_id": run_id, "status": self.final_status, "output": self.final_output}


@pytest.mark.asyncio
async def test_completion_routes_to_notification_when_conv_idle(tmp_path, monkeypatch):
    """No conv-alive file → result goes to the M20 queue."""
    from reachy_subconscious_expression_app.agents import completion_handler
    from reachy_subconscious_expression_app import notifications as notif_mod
    from reachy_subconscious_expression_app.notifications import NotificationQueue

    fresh_queue = NotificationQueue(path=tmp_path / "notif.jsonl")
    monkeypatch.setattr(notif_mod, "_DEFAULT_QUEUE", fresh_queue)
    monkeypatch.setattr(completion_handler, "CONV_ALIVE_FILE", tmp_path / "no_such")

    agent = _FakeAgent()
    agent.sse_events = [AgentEvent("hermes.tool.progress", {}), AgentEvent("completed", {})]
    handle = await agent.submit(input="hi")
    report = await completion_handler.drive_to_completion(agent, handle)

    assert report.routed_via == "notification"
    assert report.succeeded
    assert report.sse_terminal_received
    assert fresh_queue.stats()["pending"] == 1


@pytest.mark.asyncio
async def test_completion_routes_to_llm_when_conv_alive(tmp_path, monkeypatch):
    from reachy_subconscious_expression_app.agents import completion_handler

    alive = tmp_path / "alive"
    alive.touch()
    monkeypatch.setattr(completion_handler, "CONV_ALIVE_FILE", alive)
    inj = tmp_path / "inject.jsonl"
    monkeypatch.setattr(completion_handler.Path, "__new__",
                        lambda cls, p: object.__new__(cls), raising=False)
    # Simpler: patch _inject_into_live_conv directly
    captured = []
    monkeypatch.setattr(completion_handler, "_inject_into_live_conv",
                        lambda text: captured.append(text))

    agent = _FakeAgent()
    agent.sse_events = [AgentEvent("completed", {})]
    handle = await agent.submit(input="hi")
    report = await completion_handler.drive_to_completion(agent, handle)
    assert report.routed_via == "llm_inject"
    assert captured == ["the moon is up"]


@pytest.mark.asyncio
async def test_completion_dropped_on_failure(tmp_path, monkeypatch):
    from reachy_subconscious_expression_app.agents import completion_handler
    monkeypatch.setattr(completion_handler, "CONV_ALIVE_FILE", tmp_path / "no_such")

    agent = _FakeAgent()
    agent.final_status = "failed"
    agent.final_output = ""
    agent.sse_events = [AgentEvent("failed", {})]
    handle = await agent.submit(input="hi")
    report = await completion_handler.drive_to_completion(agent, handle)
    assert report.routed_via == "dropped"
    assert not report.succeeded


def test_inject_into_live_conv_concurrent_appends_atomic(tmp_path, monkeypatch):
    """Two threads hammering _inject_into_live_conv must produce a file where
    every line independently parses as JSON — flock(LOCK_EX) guarantees no
    interleaved bytes within a line. Skipped on platforms without fcntl."""
    pytest.importorskip("fcntl")

    from reachy_subconscious_expression_app.agents import completion_handler

    inj_path = tmp_path / "inject.jsonl"
    # Redirect the hard-coded /tmp path inside the function. We monkeypatch
    # the Path class at the call site by re-pointing the function's local
    # path — but since the path is constructed inside the function from a
    # literal, the cleanest hook is to monkeypatch Path inside the module.
    real_path = completion_handler.Path

    def _path_redirect(p, *a, **kw):
        if str(p) == "/tmp/reachy-conv-inject.jsonl":
            return real_path(inj_path)
        return real_path(p, *a, **kw)

    monkeypatch.setattr(completion_handler, "Path", _path_redirect)

    import threading
    N_THREADS = 2
    N_PER_THREAD = 50
    # Use a chonky payload so an interleave would actually corrupt a line.
    payload = "x" * 4096

    def _worker():
        for _ in range(N_PER_THREAD):
            completion_handler._inject_into_live_conv(payload)

    threads = [threading.Thread(target=_worker) for _ in range(N_THREADS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    lines = inj_path.read_text().splitlines()
    assert len(lines) == N_THREADS * N_PER_THREAD
    for ln in lines:
        # Each line must independently parse — no interleaving.
        obj = json.loads(ln)
        assert obj["role"] == "system"
        assert obj["content"] == payload


@pytest.mark.asyncio
async def test_completion_falls_back_to_final_when_stream_drops(tmp_path, monkeypatch):
    """SSE never emits a terminal event → handler must still call final()
    and route based on its result."""
    from reachy_subconscious_expression_app.agents import completion_handler
    monkeypatch.setattr(completion_handler, "CONV_ALIVE_FILE", tmp_path / "no_such")
    from reachy_subconscious_expression_app import notifications as notif_mod
    from reachy_subconscious_expression_app.notifications import NotificationQueue
    fresh_queue = NotificationQueue(path=tmp_path / "notif.jsonl")
    monkeypatch.setattr(notif_mod, "_DEFAULT_QUEUE", fresh_queue)

    agent = _FakeAgent()
    agent.sse_events = [AgentEvent("hermes.tool.progress", {"tick": 1})]  # no terminal
    handle = await agent.submit(input="hi")
    report = await completion_handler.drive_to_completion(agent, handle)

    assert report.sse_terminal_received is False
    assert report.routed_via == "notification"
    assert report.succeeded   # because final() said 'completed'


# ---- WebUI routes --------------------------------------------------------


@pytest.fixture
def client():
    from fastapi.testclient import TestClient
    from reachy_subconscious_expression_app.webui import server
    return TestClient(server.app)


def test_agents_tab_renders(client, isolated_agent_state, monkeypatch):
    monkeypatch.delenv(HERMES_URL_ENV, raising=False)
    r = client.get("/agents")
    assert r.status_code == 200
    assert "none" in r.text
    assert "hermes" in r.text
    assert "HERMES_URL" in r.text
    assert "(unset)" in r.text  # since we deleted the env var


def test_agents_select_route(client, isolated_agent_state):
    r = client.post("/agents/select", data={"name": "hermes"})
    assert r.json() == {"ok": True, "name": "hermes"}


def test_agents_select_unknown(client, isolated_agent_state):
    r = client.post("/agents/select", data={"name": "notreal"})
    assert r.json() == {"ok": False, "name": "notreal"}


def test_agents_enabled_route(client, isolated_agent_state, monkeypatch):
    monkeypatch.setenv(HERMES_URL_ENV, "http://10.0.0.30")
    r = client.post("/agents/enabled", data={"name": "hermes", "enabled": "0"})
    assert r.json() == {"ok": True, "name": "hermes", "enabled": False}


def test_agents_submit_with_none_agent_returns_400(client, isolated_agent_state, monkeypatch):
    monkeypatch.delenv(HERMES_URL_ENV, raising=False)
    client.post("/agents/select", data={"name": "none"})
    r = client.post("/agents/submit", data={"input": "hello"})
    assert r.status_code == 400
    body = r.json()
    assert body["agent"] == "none"
    assert "agent 'none' is selected" in body["error"]


def test_agents_submit_unconfigured_hermes_returns_400(client, isolated_agent_state, monkeypatch):
    """Submitting against unconfigured hermes errors cleanly (proof: UI works
    before env vars are set)."""
    monkeypatch.delenv(HERMES_URL_ENV, raising=False)
    client.post("/agents/select", data={"name": "hermes"})
    r = client.post("/agents/submit", data={"input": "hello"})
    assert r.status_code == 400
    assert "HERMES_URL" in r.json()["error"]


def test_selected_agent_falls_back_when_explicit_selection_is_disabled(isolated_agent_state, monkeypatch):
    """Wave 22 fix: user picks hermes then disables it — selected_agent()
    must fall back to auto-pick, not return the disabled agent."""
    monkeypatch.setenv(HERMES_URL_ENV, "http://10.0.0.30")
    ag_reg.set_selected("hermes")
    ag_reg.set_enabled("hermes", False)
    sel = ag_reg.selected_agent()
    assert sel.name != "hermes"  # fell back


def test_hermes_timeout_garbage_env_falls_back_to_120(monkeypatch):
    """Wave 22 fix: HERMES_TIMEOUT_S='not-a-number' must not crash import."""
    monkeypatch.setenv("HERMES_TIMEOUT_S", "twelve")
    import importlib
    import reachy_subconscious_expression_app.agents.hermes as hermes_mod
    importlib.reload(hermes_mod)
    assert hermes_mod.HERMES_TIMEOUT_S == 120.0
    monkeypatch.delenv("HERMES_TIMEOUT_S", raising=False)
    importlib.reload(hermes_mod)
