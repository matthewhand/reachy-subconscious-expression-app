"""M30.5 — contract tests for the LLM/MCP test harness.

Covers _MCPProxyTool wrapping, OpenAI tool-spec conversion, the
home_assistant bridge env resolver, name-collision guard, and the
run_one orchestration in --invoke / --list-mcp-tools modes.

The live "launches uvx mcp-openapi-proxy" path is exercised by a
single smoke test gated on `uvx` being on PATH. The unit tests use a
fake `ClientSession` so they run offline + deterministic.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from reachy_subconscious_expression_app.llm import llm_harness as H


# ---------------------------------------------------------------------------
# _MCPProxyTool — content flattening + error/no-content edge cases
# ---------------------------------------------------------------------------


def _fake_session(content_blocks, *, is_error=False):
    """Build a fake ClientSession.call_tool that returns the given content."""
    session = MagicMock()
    result = SimpleNamespace(content=content_blocks, isError=is_error)
    session.call_tool = AsyncMock(return_value=result)
    return session


@pytest.mark.asyncio
async def test_mcp_proxy_tool_single_text_block():
    session = _fake_session([SimpleNamespace(text="hello world")])
    tool = H._MCPProxyTool("greet", "greet user", {"type": "object"}, session)
    out = await tool(deps=None, name="ada")
    assert out == {"ok": True, "tool": "greet", "content": "hello world"}
    session.call_tool.assert_awaited_once_with("greet", {"name": "ada"})


@pytest.mark.asyncio
async def test_mcp_proxy_tool_concatenates_multiple_blocks():
    blocks = [SimpleNamespace(text="line 1"), SimpleNamespace(text="line 2")]
    tool = H._MCPProxyTool("t", "d", {}, _fake_session(blocks))
    out = await tool(deps=None)
    assert out["content"] == "line 1\nline 2"


@pytest.mark.asyncio
async def test_mcp_proxy_tool_skips_non_text_blocks():
    """Non-text blocks (image, etc.) have no .text attribute and must be skipped."""
    blocks = [SimpleNamespace(text="ok"), SimpleNamespace(image_url="http://x")]
    tool = H._MCPProxyTool("t", "d", {}, _fake_session(blocks))
    out = await tool(deps=None)
    assert out["content"] == "ok"


@pytest.mark.asyncio
async def test_mcp_proxy_tool_empty_content_returns_none():
    tool = H._MCPProxyTool("t", "d", {}, _fake_session([]))
    out = await tool(deps=None)
    assert out == {"ok": True, "tool": "t", "content": None}


@pytest.mark.asyncio
async def test_mcp_proxy_tool_propagates_is_error():
    blocks = [SimpleNamespace(text="boom: 401")]
    tool = H._MCPProxyTool("t", "d", {}, _fake_session(blocks, is_error=True))
    out = await tool(deps=None)
    assert out == {"ok": False, "tool": "t", "content": "boom: 401"}


def test_mcp_proxy_tool_falls_back_to_empty_object_schema():
    tool = H._MCPProxyTool("t", "d", None, MagicMock())  # type: ignore[arg-type]
    assert tool.parameters_schema == {"type": "object", "properties": {}}


def test_mcp_proxy_tool_description_none_becomes_empty_string():
    tool = H._MCPProxyTool("t", None, {}, MagicMock())  # type: ignore[arg-type]
    assert tool.description == ""


# ---------------------------------------------------------------------------
# to_openai_tool_spec — works on both shapes
# ---------------------------------------------------------------------------


def test_tool_spec_for_mcp_proxy_tool():
    tool = H._MCPProxyTool("get_states", "Retrieve all states", {"type": "object"}, MagicMock())
    spec = H.to_openai_tool_spec(tool)
    assert spec == {
        "type": "function",
        "function": {
            "name": "get_states",
            "description": "Retrieve all states",
            "parameters": {"type": "object"},
        },
    }


def test_tool_spec_for_plain_object_with_attrs():
    """Any object exposing name/description/parameters_schema works."""
    fake_tool = SimpleNamespace(
        name="ping",
        description="ping the server",
        parameters_schema={"type": "object", "properties": {}},
    )
    spec = H.to_openai_tool_spec(fake_tool)
    assert spec["function"]["name"] == "ping"
    assert spec["function"]["parameters"] == {"type": "object", "properties": {}}


# ---------------------------------------------------------------------------
# check_no_name_collisions — the day-1 footgun guard
# ---------------------------------------------------------------------------


def test_no_collisions_passes_silently():
    tools = [
        SimpleNamespace(name="a"),
        SimpleNamespace(name="b"),
        SimpleNamespace(name="c"),
    ]
    H.check_no_name_collisions(tools)  # no raise


def test_collisions_raise_with_offending_name():
    tools = [
        SimpleNamespace(name="get_states"),
        SimpleNamespace(name="other"),
        SimpleNamespace(name="get_states"),  # collision (e.g. profile vs MCP)
    ]
    with pytest.raises(ValueError, match="duplicate tool name"):
        H.check_no_name_collisions(tools)


def test_collisions_lists_all_dupes():
    tools = [
        SimpleNamespace(name="a"),
        SimpleNamespace(name="b"),
        SimpleNamespace(name="a"),
        SimpleNamespace(name="b"),
        SimpleNamespace(name="c"),
    ]
    with pytest.raises(ValueError) as exc:
        H.check_no_name_collisions(tools)
    msg = str(exc.value)
    assert "'a'" in msg and "'b'" in msg
    assert "'c'" not in msg


# ---------------------------------------------------------------------------
# resolve_bridge_launch — registry-driven launch config (M29.2)
# ---------------------------------------------------------------------------


def _seed_registry(tmp_path, server_id="ha_test", env_dict=None):
    """Build a minimal MCPRegistry with one server entry for testing."""
    from reachy_subconscious_expression_app.integrations.mcp_registry import MCPRegistry
    seed = {
        "version": 1,
        "servers": {
            server_id: {
                "id": server_id,
                "display_name": "Test bridge",
                "description": "d",
                "command": "uvx",
                "args": ["mcp-openapi-proxy"],
                "env": env_dict or {"SERVER_URL_OVERRIDE": "${HA_URL}/api", "API_KEY": "${HA_TOKEN}"},
            }
        },
    }
    seed_file = tmp_path / "seed.json"
    seed_file.write_text(json.dumps(seed))
    state_file = tmp_path / "state.json"
    return MCPRegistry(state_path=state_file, starter_path=seed_file)


def test_resolve_bridge_unknown_id_raises_with_known_list(tmp_path):
    reg = _seed_registry(tmp_path)
    with pytest.raises(SystemExit, match="unknown.*not in registry"):
        H.resolve_bridge_launch("not_a_real_bridge", registry=reg, env_file=tmp_path / "no.env")


def test_resolve_bridge_expands_envvars_from_base_env(tmp_path):
    reg = _seed_registry(tmp_path)
    cfg = H.resolve_bridge_launch(
        "ha_test", registry=reg,
        env_file=tmp_path / "no.env",
        base_env={"HA_URL": "http://ha.example:8123", "HA_TOKEN": "abc"},
    )
    assert cfg.command == "uvx"
    assert cfg.args == ["mcp-openapi-proxy"]
    assert cfg.env["SERVER_URL_OVERRIDE"] == "http://ha.example:8123/api"
    assert cfg.env["API_KEY"] == "abc"


def test_resolve_bridge_dotenv_overlay_fallback(tmp_path):
    """When base_env lacks the var, fall back to .env."""
    reg = _seed_registry(tmp_path)
    env_file = tmp_path / "secrets.env"
    env_file.write_text("HA_URL=http://lan\nHA_TOKEN=tok\n")
    cfg = H.resolve_bridge_launch(
        "ha_test", registry=reg,
        env_file=env_file,
        base_env={},
    )
    assert cfg.env["SERVER_URL_OVERRIDE"] == "http://lan/api"
    assert cfg.env["API_KEY"] == "tok"


def test_resolve_bridge_base_env_wins_over_dotenv(tmp_path):
    reg = _seed_registry(tmp_path)
    env_file = tmp_path / "secrets.env"
    env_file.write_text("HA_URL=http://from-file\nHA_TOKEN=from-file\n")
    cfg = H.resolve_bridge_launch(
        "ha_test", registry=reg,
        env_file=env_file,
        base_env={"HA_URL": "http://from-env", "HA_TOKEN": "from-env"},
    )
    assert cfg.env["SERVER_URL_OVERRIDE"] == "http://from-env/api"


def test_resolve_bridge_missing_envvar_raises_named_error(tmp_path):
    from reachy_subconscious_expression_app.integrations.mcp_launch import MissingEnvVar
    reg = _seed_registry(tmp_path)
    with pytest.raises(MissingEnvVar) as exc:
        H.resolve_bridge_launch(
            "ha_test", registry=reg,
            env_file=tmp_path / "no.env",
            base_env={},
        )
    # Whichever variable is hit first, the message must name it
    assert exc.value.var in {"HA_URL", "HA_TOKEN"}
    assert exc.value.var in str(exc.value)


# ---------------------------------------------------------------------------
# _apply_tool_filter — M29.3 whitelist/blacklist semantics
# ---------------------------------------------------------------------------


def _make_remote_tools(names):
    return [SimpleNamespace(name=n) for n in names]


def test_filter_none_passes_all_tools():
    server = SimpleNamespace(tool_filter={"mode": "none", "tools": []})
    out = H._apply_tool_filter(_make_remote_tools(["a", "b", "c"]), server)
    assert [t.name for t in out] == ["a", "b", "c"]


def test_filter_no_attr_passes_all_tools():
    """A server without `tool_filter` attribute means no filtering — all pass."""
    server = SimpleNamespace()
    out = H._apply_tool_filter(_make_remote_tools(["a", "b"]), server)
    assert [t.name for t in out] == ["a", "b"]


def test_filter_whitelist_keeps_only_named():
    server = SimpleNamespace(tool_filter={"mode": "whitelist", "tools": ["a", "c"]})
    out = H._apply_tool_filter(_make_remote_tools(["a", "b", "c", "d"]), server)
    assert [t.name for t in out] == ["a", "c"]


def test_filter_blacklist_drops_named():
    server = SimpleNamespace(tool_filter={"mode": "blacklist", "tools": ["b", "d"]})
    out = H._apply_tool_filter(_make_remote_tools(["a", "b", "c", "d"]), server)
    assert [t.name for t in out] == ["a", "c"]


def test_filter_empty_whitelist_drops_everything():
    """An empty whitelist means 'allow nothing' — explicit lockdown."""
    server = SimpleNamespace(tool_filter={"mode": "whitelist", "tools": []})
    out = H._apply_tool_filter(_make_remote_tools(["a", "b"]), server)
    assert out == []


# ---------------------------------------------------------------------------
# run_one — orchestration, error codes, --invoke / --list-mcp-tools paths
# ---------------------------------------------------------------------------


@pytest.fixture
def _patched_loader(monkeypatch):
    """Bypass the real Tool-subclass loader; return one fake tool."""
    _fake = SimpleNamespace(
        name="fake_profile_tool",
        description="d",
        parameters_schema={"type": "object", "properties": {}},
    )

    async def _call(deps=None, **kwargs):
        return {"ok": True, "echoed": kwargs}

    # Bolt on an async __call__
    class _FakeTool:
        name = "fake_profile_tool"
        description = "d"
        parameters_schema = {"type": "object", "properties": {}}

        async def __call__(self, deps, **kwargs):
            return {"ok": True, "echoed": kwargs}

    monkeypatch.setattr(H, "load_tool_instances", lambda _p: [_FakeTool()])
    return _FakeTool


@pytest.mark.asyncio
async def test_run_one_list_mcp_tools_without_bridge_returns_2(_patched_loader):
    rc = await H.run_one(prompt=None, list_mcp_tools=True, mcp_bridge=None)
    assert rc == 2


@pytest.mark.asyncio
async def test_run_one_invoke_unknown_tool_returns_4(_patched_loader):
    rc = await H.run_one(prompt=None, invoke="does_not_exist")
    assert rc == 4


@pytest.mark.asyncio
async def test_run_one_invoke_dispatches_known_tool(_patched_loader, capsys):
    rc = await H.run_one(
        prompt=None,
        invoke="fake_profile_tool",
        invoke_args={"x": 1},
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "MANUAL INVOKE" in out
    assert "fake_profile_tool" in out
    assert "'echoed': {'x': 1}" in out  # redacted diagnostic repr


@pytest.mark.asyncio
async def test_run_one_dry_run_prints_tool_inventory(_patched_loader, capsys, tmp_path, monkeypatch):
    profile = tmp_path / "profile"
    profile.mkdir()
    (profile / "tools.txt").write_text("fake_profile_tool\n")
    (profile / "instructions.txt").write_text("base instructions.")
    # MCPRegistry returns empty addendum on a fresh state file
    monkeypatch.setattr(H, "DEFAULT_PROFILE_DIR", profile)
    rc = await H.run_one(prompt="hi", dry_run=True, profile_dir=profile)
    assert rc == 0
    out = capsys.readouterr().out
    payload = json.loads(out[out.index("{"):])
    assert payload["tool_count"] == 1
    assert payload["tool_names"] == ["fake_profile_tool"]
    assert "base instructions" in payload["system_prompt_first_300"]


@pytest.mark.asyncio
async def test_run_one_missing_profile_returns_2(_patched_loader, tmp_path):
    rc = await H.run_one(prompt="x", profile_dir=tmp_path / "nope")
    assert rc == 2


# ---------------------------------------------------------------------------
# main(argv=...) — argparse + JSON validation
# ---------------------------------------------------------------------------


def test_main_invalid_invoke_args_json_returns_2(capsys):
    rc = H.main(["--invoke", "x", "--invoke-args", "{not json"])
    assert rc == 2


# ---------------------------------------------------------------------------
# Live smoke — only runs when uvx + HA env vars are present
# ---------------------------------------------------------------------------


_HA_SPEC = Path.home() / "refs" / "openapi-specs" / "home-assistant.yaml"


def _ha_creds_available() -> bool:
    import os
    if os.environ.get("HA_URL") and os.environ.get("HA_TOKEN"):
        return True
    env_file = Path.home() / "reachy-boot" / ".env"
    if env_file.exists():
        text = env_file.read_text()
        return "HA_URL=" in text and "HA_TOKEN=" in text
    return False


def _network_smoke_reachable() -> bool:
    """Reachability gate for the live-bridge smoke test.

    Creds being present is necessary but NOT sufficient: this test spawns
    ``uvx`` (which may resolve pypi to fetch mcp-openapi-proxy) and talks to
    the HA host over the LAN. When either is unreachable the test cannot
    assert anything and must SKIP, not fail — an offline gate is not a
    regression. A ~1.5 s socket connect, no payload.
    """
    import os
    import re
    import socket

    def _reachable(host: str, port: int) -> bool:
        try:
            with socket.create_connection((host, port), timeout=1.5):
                return True
        except OSError:
            return False

    ha_url = os.environ.get("HA_URL", "")
    if not ha_url:
        env_file = Path.home() / "reachy-boot" / ".env"
        if env_file.exists():
            m = re.search(r"^HA_URL=(.+)$", env_file.read_text(), re.M)
            if m:
                ha_url = m.group(1).strip()
    m = re.match(r"https?://([^:/]+)(?::(\d+))?", ha_url)
    if m:
        host = m.group(1)
        port = int(m.group(2) or (443 if ha_url.startswith("https") else 80))
        if not _reachable(host, port):
            return False
    # uvx may need pypi to fetch the proxy (skipped if cached, but we can't
    # tell cheaply); require it reachable so a DNS-down gate skips, not fails.
    return _reachable("pypi.org", 443)


@pytest.mark.skipif(
    not os.environ.get("REACHY_RUN_LIVE_HA_TESTS")
    or shutil.which("uvx") is None or not _HA_SPEC.exists()
    or not _ha_creds_available() or not _network_smoke_reachable(),
    reason="live HA test: set REACHY_RUN_LIVE_HA_TESTS=1 (+ uvx / HA spec / "
           "HA creds / reachable HA+pypi) to run; skipped by default so the "
           "deterministic gate never depends on live network/subprocess timing",
)
@pytest.mark.asyncio
async def test_smoke_real_bridge_lists_tools_and_invokes_get_config():
    """End-to-end live: launches uvx mcp-openapi-proxy@0.3.3, fetches the
    matthewhand HA spec, lists tools, and calls `get_config` — a read-only
    HA REST call (no side effects on the user's home; the authoritative
    spec's VERIFY step #1). Proves the full path: subprocess → MCP stdio →
    HA REST over LAN with the EXTRA_HEADERS bearer token.

    Slow (~10-20s, spawns subprocess + network)."""
    rc = await H.run_one(
        prompt=None,
        mcp_bridge="home_assistant",
        invoke="get_config",
        invoke_args={},
    )
    assert rc == 0
