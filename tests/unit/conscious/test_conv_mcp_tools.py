"""Contract tests for M97 — surface enabled MCP bridges to the LIVE conversation.

M97 opens every ENABLED registry bridge (Home Assistant and friends), lists +
whitelists its tools, and adds each as a namespaced conv tool so the realtime
voice model can actuate the home mid-conversation (read state AND call services).

Everything here is OFFLINE: a fake bridge-opener returns fake ``_MCPProxyTool``-
like objects whose ``__call__`` proxies to a fake ``session.call_tool`` — we NEVER
spawn a uvx subprocess or hit a real MCP server / real Home Assistant. The conv
registry is a stubbed ``core_tools`` module (the sleep/agent/guide seam pattern).

Covered:
  * toggle default-ON + off=no-op (kill switch);
  * install opens enabled bridges, namespaced tools land in BOTH registry globals;
  * disabled bridge not opened; a FAILED bridge is skipped, others still install;
  * tool-call proxies to the session and returns its result dict;
  * tool-call timeout AND error return an error dict (never raise);
  * remove restores globals byte-clean AND tears down every bridge (stack closed,
    host loop/thread stopped — no leak);
  * install/remove are no-dup / idempotent / conv-absent-safe / None-safe;
  * TOOL_WHITELIST honoured (via the real llm_harness _apply_tool_filter);
  * spec shapes valid; namespacing scheme (collision-free, length-capped).
"""

from __future__ import annotations

import asyncio
import sys
import threading
import types

import pytest

from reachy_subconscious_expression_app.conscious import (
    conv_mcp_settings,
    conv_mcp_tools,
)
from reachy_subconscious_expression_app.conscious.conv_mcp_tools import (
    MCPHost,
    _ConvMCPTool,
    install_mcp_tools,
    namespaced_name,
    remove_mcp_tools,
)


# ---- fakes (no uvx, no MCP server, no HA) --------------------------------


class FakeProxyTool:
    """Stand-in for llm_harness._MCPProxyTool: name/description/schema + async
    __call__ that proxies to a fake session. ``__call__`` is awaited on the
    HOST loop (that's where the real proxy's ClientSession lives)."""

    def __init__(self, name, *, result=None, raises=None, sleep_s=0.0,
                 description="do a thing", schema=None):
        self.name = name
        self.description = description
        self.parameters_schema = schema or {"type": "object", "properties": {}}
        self._result = result if result is not None else {"ok": True, "tool": name}
        self._raises = raises
        self._sleep_s = sleep_s
        self.calls = []

    async def __call__(self, deps, **kwargs):
        self.calls.append(kwargs)
        if self._sleep_s:
            await asyncio.sleep(self._sleep_s)
        if self._raises is not None:
            raise self._raises
        return self._result


class CloseProbe:
    """Records whether the REAL host AsyncExitStack was aclose()'d — proof the
    sessions/subprocesses were torn down (no leak). Registered as an
    ``enter_async_context`` whose ``__aexit__`` fires on ``stack.aclose()``."""

    def __init__(self):
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self.closed = True
        return False


def make_opener(bridge_tools, *, fail=frozenset(), close_probe=None):
    """Build a fake BridgeOpener — NEVER spawns uvx.

    ``bridge_tools``: {bridge_id: [FakeProxyTool, ...]}.
    ``fail``: bridge ids whose open raises (skipped-bridge path).
    ``close_probe``: a :class:`CloseProbe` registered on the real host stack so
    a test can assert the stack was aclose()'d on teardown (leak assertion).
    """
    async def _opener(stack, bridge_id):
        if close_probe is not None:
            await stack.enter_async_context(close_probe)
        if bridge_id in fail:
            raise RuntimeError(f"bridge {bridge_id} failed to launch")
        return list(bridge_tools.get(bridge_id, []))
    return _opener


class FakeRegistry:
    """Minimal registry exposing list_enabled() like MCPRegistry."""

    def __init__(self, enabled_ids):
        self._enabled = [types.SimpleNamespace(id=i) for i in enabled_ids]

    def list_enabled(self):
        return list(self._enabled)


@pytest.fixture
def fake_core(monkeypatch):
    """Install a fake reachy_mini_conversation_app.tools.core_tools module."""
    pkg = types.ModuleType("reachy_mini_conversation_app")
    tools_pkg = types.ModuleType("reachy_mini_conversation_app.tools")
    core = types.ModuleType("reachy_mini_conversation_app.tools.core_tools")
    core.ALL_TOOLS = {"camera": object(), "do_nothing": object()}
    core.ALL_TOOL_SPECS = [{"name": "camera"}, {"name": "do_nothing"}]
    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app", pkg)
    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app.tools", tools_pkg)
    monkeypatch.setitem(
        sys.modules, "reachy_mini_conversation_app.tools.core_tools", core
    )
    return core


@pytest.fixture(autouse=True)
def _isolate_toggle_file(monkeypatch, tmp_path):
    """Point the M97 toggle file at tmp so tests never read/write the operator's
    real ~/.local/state/reachy/mcp-in-conversation (default-ON otherwise).

    We patch the resolved module constant directly (it is computed once at
    import via persistent_path), the same way test_settings_registry isolates
    it — setting the env var after import would be ignored."""
    monkeypatch.setattr(
        conv_mcp_settings, "MCP_IN_CONV_FILE", tmp_path / "mcp-in-conversation"
    )


# ---- namespacing (pure) --------------------------------------------------


def test_namespaced_name_prefixes_bridge_id():
    assert namespaced_name("home_assistant", "get_states") == \
        "home_assistant_get_states"
    assert namespaced_name(
        "home_assistant", "post_services_by_domain_by_service"
    ) == "home_assistant_post_services_by_domain_by_service"


def test_namespaced_name_avoids_collision_across_bridges():
    a = namespaced_name("home_assistant", "get_states")
    b = namespaced_name("other_bridge", "get_states")
    assert a != b


def test_namespaced_name_sanitises_and_caps_length():
    name = namespaced_name("home_assistant", "weird/name with spaces!")
    assert all(c.isalnum() or c in "_-" for c in name)
    long = namespaced_name("home_assistant", "x" * 200)
    assert len(long) <= 64
    assert long.startswith("home_assistant_")


def test_namespaced_name_long_names_stay_distinct():
    """Two distinct remote names that share a long common prefix must NOT clip
    to the same namespaced name (a hash suffix keeps them distinct), else one
    tool silently shadows the other + the realtime API rejects the dup name."""
    common = "a" * 60
    n1 = namespaced_name("home_assistant", common + "_first")
    n2 = namespaced_name("home_assistant", common + "_second")
    assert len(n1) <= 64 and len(n2) <= 64
    assert n1 != n2
    assert n1.startswith("home_assistant_") and n2.startswith("home_assistant_")


# ---- toggle --------------------------------------------------------------


def test_toggle_default_on():
    # No file written -> default ON.
    assert conv_mcp_settings.enabled() is True


def test_toggle_off_then_on_roundtrips():
    conv_mcp_settings.set_enabled(False)
    assert conv_mcp_settings.enabled() is False
    conv_mcp_settings.set_enabled(True)
    assert conv_mcp_settings.enabled() is True


def test_install_noop_when_toggle_off(fake_core):
    conv_mcp_settings.set_enabled(False)
    opener = make_opener({"home_assistant": [FakeProxyTool("get_states")]})
    token = install_mcp_tools(
        registry=FakeRegistry(["home_assistant"]), opener=opener
    )
    assert token is None
    # Nothing was added to the registry.
    assert all(not k.startswith("home_assistant_") for k in fake_core.ALL_TOOLS)


# ---- install / registry mutation -----------------------------------------


def test_install_adds_namespaced_tools_to_both_globals(fake_core):
    opener = make_opener({
        "home_assistant": [
            FakeProxyTool("get_states"),
            FakeProxyTool("post_services_by_domain_by_service"),
        ],
    })
    token = install_mcp_tools(
        registry=FakeRegistry(["home_assistant"]), opener=opener
    )
    try:
        assert token is not None
        assert "home_assistant_get_states" in fake_core.ALL_TOOLS
        assert "home_assistant_post_services_by_domain_by_service" in fake_core.ALL_TOOLS
        spec_names = {s["name"] for s in fake_core.ALL_TOOL_SPECS}
        assert "home_assistant_get_states" in spec_names
        assert "home_assistant_post_services_by_domain_by_service" in spec_names
        # Pre-existing tools untouched.
        assert "camera" in fake_core.ALL_TOOLS
        assert "do_nothing" in fake_core.ALL_TOOLS
    finally:
        remove_mcp_tools(token)


def test_install_returns_none_when_no_bridges_enabled(fake_core):
    token = install_mcp_tools(registry=FakeRegistry([]), opener=make_opener({}))
    assert token is None


def test_install_returns_none_when_conv_absent(monkeypatch):
    monkeypatch.setitem(
        sys.modules, "reachy_mini_conversation_app.tools.core_tools", None
    )
    opener = make_opener({"home_assistant": [FakeProxyTool("get_states")]})
    # conv core_tools import yields None -> install bails before opening a host.
    token = install_mcp_tools(
        registry=FakeRegistry(["home_assistant"]), opener=opener
    )
    assert token is None


def test_failed_bridge_skipped_others_still_install(fake_core):
    opener = make_opener(
        {
            "good_bridge": [FakeProxyTool("ping")],
            "home_assistant": [FakeProxyTool("get_states")],
        },
        fail={"home_assistant"},
    )
    token = install_mcp_tools(
        registry=FakeRegistry(["home_assistant", "good_bridge"]), opener=opener
    )
    try:
        assert token is not None
        host = token[0]
        assert "home_assistant" in host.failed
        assert "good_bridge" in host.opened
        # The good bridge's tool installed; the failed bridge's did not.
        assert "good_bridge_ping" in fake_core.ALL_TOOLS
        assert "home_assistant_get_states" not in fake_core.ALL_TOOLS
    finally:
        remove_mcp_tools(token)


def test_install_returns_none_when_bridges_open_no_tools(fake_core):
    """Bridges open but expose zero tools (after whitelist) -> nothing to add,
    host torn down, token None."""
    opener = make_opener({"home_assistant": []})
    token = install_mcp_tools(
        registry=FakeRegistry(["home_assistant"]), opener=opener
    )
    assert token is None
    assert all(not k.startswith("home_assistant_") for k in fake_core.ALL_TOOLS)


def test_double_install_no_duplicate_specs(fake_core):
    opener = make_opener({"home_assistant": [FakeProxyTool("get_states")]})
    t1 = install_mcp_tools(registry=FakeRegistry(["home_assistant"]), opener=opener)
    t2 = install_mcp_tools(registry=FakeRegistry(["home_assistant"]), opener=opener)
    try:
        names = [s["name"] for s in fake_core.ALL_TOOL_SPECS]
        assert names.count("home_assistant_get_states") == 1
    finally:
        remove_mcp_tools(t2)
        remove_mcp_tools(t1)


# ---- tool-call proxy behaviour -------------------------------------------


def test_tool_call_proxies_to_session_and_returns_result(fake_core):
    proxy = FakeProxyTool(
        "post_services_by_domain_by_service",
        result={"ok": True, "tool": "post_services_by_domain_by_service",
                "content": "light turned on"},
    )
    opener = make_opener({"home_assistant": [proxy]})
    token = install_mcp_tools(
        registry=FakeRegistry(["home_assistant"]), opener=opener
    )
    try:
        tool = fake_core.ALL_TOOLS[
            "home_assistant_post_services_by_domain_by_service"]
        out = asyncio.run(tool(None, domain="light", service="turn_on"))
        assert out["ok"] is True
        assert out["content"] == "light turned on"
        # The call reached the underlying proxy/session with the right args.
        assert proxy.calls == [{"domain": "light", "service": "turn_on"}]
    finally:
        remove_mcp_tools(token)


def test_tool_call_error_returns_error_dict_no_raise(fake_core):
    proxy = FakeProxyTool("get_states", raises=ValueError("HA refused"))
    opener = make_opener({"home_assistant": [proxy]})
    token = install_mcp_tools(
        registry=FakeRegistry(["home_assistant"]), opener=opener
    )
    try:
        tool = fake_core.ALL_TOOLS["home_assistant_get_states"]
        out = asyncio.run(tool(None))  # must NOT raise
        assert "error" in out
        assert "ValueError" in out["error"]
        assert out["tool"] == "home_assistant_get_states"
    finally:
        remove_mcp_tools(token)


def test_tool_call_timeout_returns_error_dict_no_raise(fake_core):
    # A slow proxy + a tiny per-call timeout -> timeout error dict, never raises.
    proxy = FakeProxyTool("get_states", sleep_s=2.0)
    opener = make_opener({"home_assistant": [proxy]})
    token = install_mcp_tools(
        registry=FakeRegistry(["home_assistant"]), opener=opener, timeout_s=0.1
    )
    try:
        tool = fake_core.ALL_TOOLS["home_assistant_get_states"]
        out = asyncio.run(tool(None))
        assert out.get("timed_out") is True
        assert "error" in out
    finally:
        remove_mcp_tools(token)


def test_tool_timeout_env_override(monkeypatch):
    monkeypatch.setenv("REACHY_MCP_TOOL_TIMEOUT_S", "5")
    assert conv_mcp_tools._tool_timeout_s() == 5.0
    monkeypatch.setenv("REACHY_MCP_TOOL_TIMEOUT_S", "not-a-number")
    assert conv_mcp_tools._tool_timeout_s() == conv_mcp_tools.DEFAULT_TOOL_TIMEOUT_S
    monkeypatch.setenv("REACHY_MCP_TOOL_TIMEOUT_S", "-1")
    assert conv_mcp_tools._tool_timeout_s() == conv_mcp_tools.DEFAULT_TOOL_TIMEOUT_S


# ---- remove: restore + teardown (leak-free) ------------------------------


def test_remove_restores_globals_byte_clean(fake_core):
    original_tools = dict(fake_core.ALL_TOOLS)
    original_specs = list(fake_core.ALL_TOOL_SPECS)
    opener = make_opener({"home_assistant": [FakeProxyTool("get_states")]})
    token = install_mcp_tools(
        registry=FakeRegistry(["home_assistant"]), opener=opener
    )
    remove_mcp_tools(token)
    assert fake_core.ALL_TOOLS == original_tools
    assert fake_core.ALL_TOOL_SPECS == original_specs


def test_remove_tears_down_every_bridge(fake_core):
    probe = CloseProbe()
    opener = make_opener(
        {"home_assistant": [FakeProxyTool("get_states")]}, close_probe=probe
    )
    token = install_mcp_tools(
        registry=FakeRegistry(["home_assistant"]), opener=opener
    )
    host = token[0]
    thread = host._thread
    assert thread is not None and thread.is_alive()
    remove_mcp_tools(token)
    # The single AsyncExitStack holding all sessions was closed (no leak).
    assert probe.closed is True
    # The host loop/thread were stopped + joined (no zombie thread/loop).
    assert host._loop is None
    assert host._thread is None
    assert not thread.is_alive()


def test_remove_with_none_token_leaves_registry_untouched(fake_core):
    """remove(None) — nothing was installed — is a clean no-op: it must not
    raise AND must not mutate the existing tool registry."""
    before = dict(fake_core.ALL_TOOLS)
    remove_mcp_tools(None)
    assert fake_core.ALL_TOOLS == before


def test_remove_tears_down_host_even_if_registry_restore_raises(fake_core):
    """If the registry restore blows up, the host (subprocesses!) is STILL torn
    down — we never leak the heavy resource."""
    probe = CloseProbe()
    opener = make_opener(
        {"home_assistant": [FakeProxyTool("get_states")]}, close_probe=probe
    )
    token = install_mcp_tools(
        registry=FakeRegistry(["home_assistant"]), opener=opener
    )
    host = token[0]
    # Make the core_tools import inside remove() fail by removing the module.
    sys.modules["reachy_mini_conversation_app.tools.core_tools"] = None
    remove_mcp_tools(token)
    assert probe.closed is True
    assert not host._thread or not host._thread.is_alive()


# ---- TOOL_WHITELIST (M29.3) honoured via real _apply_tool_filter ----------


def test_tool_whitelist_honoured():
    """The real llm_harness._apply_tool_filter drops non-whitelisted tools; the
    opener path runs it, so only whitelisted tools become conv tools. We test
    the filter directly against a server config carrying a whitelist."""
    from reachy_subconscious_expression_app.llm.llm_harness import _apply_tool_filter

    remote = [
        types.SimpleNamespace(name="get_states"),
        types.SimpleNamespace(name="post_services_by_domain_by_service"),
        types.SimpleNamespace(name="dangerous_tool"),
    ]
    server = types.SimpleNamespace(tool_filter={
        "mode": "whitelist",
        "tools": ["get_states", "post_services_by_domain_by_service"],
    })
    kept = {t.name for t in _apply_tool_filter(remote, server)}
    assert kept == {"get_states", "post_services_by_domain_by_service"}
    assert "dangerous_tool" not in kept


# ---- spec shape ----------------------------------------------------------


def test_spec_shape_matches_conv_function_spec(fake_core):
    schema = {
        "type": "object",
        "properties": {"entity_id": {"type": "string"}},
        "required": ["entity_id"],
    }
    proxy = FakeProxyTool("get_states", description="read HA states", schema=schema)
    opener = make_opener({"home_assistant": [proxy]})
    token = install_mcp_tools(
        registry=FakeRegistry(["home_assistant"]), opener=opener
    )
    try:
        tool = fake_core.ALL_TOOLS["home_assistant_get_states"]
        spec = tool.spec()
        assert spec["type"] == "function"
        assert spec["name"] == "home_assistant_get_states"
        assert spec["description"] == "read HA states"
        assert spec["parameters"] == schema
    finally:
        remove_mcp_tools(token)


# ---- MCPHost lifecycle (direct) ------------------------------------------


def test_host_start_open_and_close_lifecycle():
    probe = CloseProbe()
    opener = make_opener(
        {"home_assistant": [FakeProxyTool("get_states")]}, close_probe=probe
    )
    host = MCPHost(["home_assistant"], opener=opener)
    host.start()
    try:
        assert host.opened["home_assistant"]
        tools = host.conv_tools()
        assert len(tools) == 1
        assert isinstance(tools[0], _ConvMCPTool)
        assert tools[0].name == "home_assistant_get_states"
        # run_on_host actually executes the coroutine on the host loop.
        proxy = host.opened["home_assistant"][0]
        out = asyncio.run(host.run_on_host(proxy(None, x=1), timeout=5))
        assert out["ok"] is True
    finally:
        host.close()
    assert probe.closed is True
    assert host._loop is None


def test_wedged_bridge_is_cancelled_skipped_not_hung():
    """A bridge that HANGS during open is bounded by the per-bridge setup
    timeout, cancelled in-task (so anyio can terminate its uvx subprocess),
    marked failed, and does NOT hang setup — the healthy bridge still opens.

    Regression: start() previously used fut.result(timeout) which cannot cancel
    a wedged _setup task, leaking the uvx subprocess + a pending task and
    contradicting the module's no-zombie guarantee.
    """
    cancelled = {"hit": False}

    async def opener(stack, bridge_id):
        if bridge_id == "wedged":
            try:
                await asyncio.sleep(30)          # simulate a hung stdio handshake
            except asyncio.CancelledError:
                cancelled["hit"] = True          # cancellation reached the opener
                raise
        return [FakeProxyTool(f"{bridge_id}_tool")]

    host = MCPHost(["wedged", "good"], opener=opener, setup_timeout_s=0.3)
    host.start()
    try:
        assert "wedged" in host.failed           # bounded + skipped, not hung
        assert "good" in host.opened             # the healthy bridge still opened
        assert cancelled["hit"] is True          # the wedged opener was cancelled
    finally:
        host.close()
