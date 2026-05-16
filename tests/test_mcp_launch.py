"""M29.2 — contract tests for the env-var expansion + LaunchConfig resolver."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from reachy_subconscious_expression_app.mcp_launch import (
    LaunchConfig,
    MissingEnvVar,
    expand_env_dict,
    expand_env_value,
    parse_dotenv,
    resolve_server,
    resolved_env_pool,
)


# ---- parse_dotenv ---------------------------------------------------------


def test_parse_dotenv_missing_file_returns_empty(tmp_path):
    assert parse_dotenv(tmp_path / "missing.env") == {}


def test_parse_dotenv_basic(tmp_path):
    p = tmp_path / ".env"
    p.write_text("FOO=bar\nBAZ=qux\n")
    assert parse_dotenv(p) == {"FOO": "bar", "BAZ": "qux"}


def test_parse_dotenv_strips_quotes(tmp_path):
    p = tmp_path / ".env"
    p.write_text('A="double"\nB=\'single\'\nC=naked\n')
    assert parse_dotenv(p) == {"A": "double", "B": "single", "C": "naked"}


def test_parse_dotenv_ignores_comments_and_blanks(tmp_path):
    p = tmp_path / ".env"
    p.write_text("# this is a comment\n\nFOO=bar\n   # indented comment\n")
    assert parse_dotenv(p) == {"FOO": "bar"}


def test_parse_dotenv_value_can_contain_equals(tmp_path):
    """partition('=') splits only on the first =, so JWT-style values with = survive."""
    p = tmp_path / ".env"
    p.write_text("TOKEN=abc=def=ghi\n")
    assert parse_dotenv(p) == {"TOKEN": "abc=def=ghi"}


def test_parse_dotenv_skips_lines_without_equals(tmp_path):
    p = tmp_path / ".env"
    p.write_text("not a key value line\nFOO=bar\n")
    assert parse_dotenv(p) == {"FOO": "bar"}


# ---- expand_env_value -----------------------------------------------------


def test_expand_simple_var():
    assert expand_env_value("${X}", {"X": "y"}) == "y"


def test_expand_inside_url():
    assert expand_env_value("${HA_URL}/api", {"HA_URL": "http://lan"}) == "http://lan/api"


def test_expand_multiple_in_one_string():
    out = expand_env_value("${A}-${B}", {"A": "1", "B": "2"})
    assert out == "1-2"


def test_expand_literal_dollar_outside_braces_is_kept():
    """A bare $ or $VAR (no braces) is NOT expanded — keeps the rule explicit."""
    assert expand_env_value("$X $VAR price: $5", {"X": "should-not"}) == "$X $VAR price: $5"


def test_expand_missing_var_raises_missing_env_var():
    with pytest.raises(MissingEnvVar) as exc:
        expand_env_value("${MISSING}", {})
    assert exc.value.var == "MISSING"
    assert "MISSING" in str(exc.value)


def test_expand_missing_var_includes_field_in_message():
    with pytest.raises(MissingEnvVar) as exc:
        expand_env_value("${MISSING}", {}, in_field="API_KEY")
    assert "API_KEY" in str(exc.value)


def test_expand_no_refs_returns_input_unchanged():
    assert expand_env_value("plain text", {}) == "plain text"


def test_expand_underscored_var_name():
    assert expand_env_value("${_PRIVATE_VAR}", {"_PRIVATE_VAR": "ok"}) == "ok"


def test_expand_invalid_brace_form_left_alone():
    """${1foo} starts with a digit — not a legal env var name, so the regex won't match."""
    assert expand_env_value("${1foo}", {"1foo": "wat"}) == "${1foo}"


# ---- expand_env_dict ------------------------------------------------------


def test_expand_env_dict_preserves_keys():
    pool = {"HA_TOKEN": "tok"}
    out = expand_env_dict({"API_KEY": "${HA_TOKEN}", "STATIC": "literal"}, pool)
    assert out == {"API_KEY": "tok", "STATIC": "literal"}


def test_expand_env_dict_missing_var_names_the_field():
    """Error message should say WHICH dict key had the unresolved reference."""
    with pytest.raises(MissingEnvVar) as exc:
        expand_env_dict({"API_KEY": "${MISSING}"}, {})
    assert "API_KEY" in str(exc.value)


# ---- resolved_env_pool ----------------------------------------------------


def test_pool_base_env_overrides_dotenv(tmp_path):
    p = tmp_path / ".env"
    p.write_text("X=from-file\n")
    pool = resolved_env_pool(env_file=p, base_env={"X": "from-base"})
    assert pool["X"] == "from-base"


def test_pool_dotenv_fills_gaps(tmp_path):
    p = tmp_path / ".env"
    p.write_text("ONLY_IN_FILE=yes\n")
    pool = resolved_env_pool(env_file=p, base_env={"OTHER": "v"})
    assert pool["ONLY_IN_FILE"] == "yes"
    assert pool["OTHER"] == "v"


# ---- resolve_server -------------------------------------------------------


def test_resolve_server_happy_path(tmp_path):
    """End-to-end: an MCPServerConfig-like with ${VAR} env → LaunchConfig with expansion."""
    server = SimpleNamespace(
        id="x",
        command="uvx",
        args=["mcp-openapi-proxy"],
        env={"SERVER_URL_OVERRIDE": "${BASE}/api", "API_KEY": "${SECRET}"},
    )
    env_file = tmp_path / ".env"
    env_file.write_text("SECRET=fallback\n")
    cfg = resolve_server(
        server,
        env_file=env_file,
        base_env={"BASE": "http://x"},
    )
    assert isinstance(cfg, LaunchConfig)
    assert cfg.server_id == "x"
    assert cfg.command == "uvx"
    assert cfg.args == ["mcp-openapi-proxy"]
    assert cfg.env == {"SERVER_URL_OVERRIDE": "http://x/api", "API_KEY": "fallback"}


def test_resolve_server_missing_var_propagates(tmp_path):
    server = SimpleNamespace(
        id="x", command="uvx", args=[], env={"K": "${ABSENT}"},
    )
    with pytest.raises(MissingEnvVar):
        resolve_server(server, env_file=tmp_path / "no.env", base_env={})


def test_resolve_server_no_refs_passes_through(tmp_path):
    server = SimpleNamespace(
        id="x", command="uvx", args=["arg"], env={"K": "literal"},
    )
    cfg = resolve_server(server, env_file=tmp_path / "no.env", base_env={})
    assert cfg.env == {"K": "literal"}


def test_resolve_server_args_not_mutated():
    """LaunchConfig should hold a copy of args — mutating one shouldn't touch the other."""
    server = SimpleNamespace(id="x", command="uvx", args=["a", "b"], env={})
    cfg = resolve_server(server, env_file=Path("/nope"), base_env={})
    cfg.args.append("c")
    assert server.args == ["a", "b"]


# ---- MissingEnvVar exception contract -------------------------------------


def test_missing_env_var_is_a_valueerror():
    """Library code that catches ValueError catches this too."""
    err = MissingEnvVar("X")
    assert isinstance(err, ValueError)
    assert err.var == "X"
