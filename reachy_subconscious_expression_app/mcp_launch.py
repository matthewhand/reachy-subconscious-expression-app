"""M29.2 — Resolve MCP server configs into launchable form.

The seed/state JSON for an MCP server may reference secrets via
`${ENVVAR}` notation, e.g. `"API_KEY": "${BOX_API_KEY}"`. This module:

  - reads a `.env` file overlay
  - merges it under `os.environ` (env wins)
  - expands `${VAR}` references in the server's env dict
  - returns a `LaunchConfig` ready to hand to `stdio_client`

If a referenced variable is unset in both env and .env, we raise a
`MissingEnvVar` error naming exactly what's missing — no silent
"connect with literal ${BOX_API_KEY} as the key" footgun.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping


ENV_REF_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class MissingEnvVar(ValueError):
    """Raised when a server config references ${VAR} that isn't set anywhere."""

    def __init__(self, var: str, *, in_field: str | None = None):
        self.var = var
        self.in_field = in_field
        super().__init__(
            f"environment variable {var!r} is referenced "
            f"{'in field ' + repr(in_field) + ' ' if in_field else ''}"
            f"but is not set (checked os.environ + the .env file). "
            "Add it to your .env or export it before launching."
        )


@dataclass(frozen=True)
class LaunchConfig:
    """Fully resolved spawn parameters for one MCP server subprocess."""

    server_id: str
    command: str
    args: list[str]
    env: dict[str, str]


def parse_dotenv(path: Path) -> dict[str, str]:
    """Minimal `.env` parser. Returns {} if the file is absent.

    Lines: `KEY=value` or `KEY="value"` or `KEY='value'`. Ignores blanks
    and `#` comments. Does NOT itself perform `${VAR}` expansion (that's
    `expand_env_value`'s job — keeps `.env` values literal).
    """
    if not path.exists():
        return {}
    out: dict[str, str] = {}
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip()
        if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
            val = val[1:-1]
        if key:
            out[key] = val
    return out


def resolved_env_pool(env_file: Path | None = None, base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Build the variable pool used for expansion: dotenv overlaid by base_env.

    Precedence: base_env (typically `os.environ`) WINS over the .env file —
    process-level overrides always trump on-disk defaults.
    """
    dotenv = parse_dotenv(env_file) if env_file is not None else {}
    base = dict(base_env) if base_env is not None else dict(os.environ)
    return {**dotenv, **base}


def expand_env_value(s: str, pool: Mapping[str, str], *, in_field: str | None = None) -> str:
    """Expand every `${VAR}` reference in `s` against `pool`. Raise MissingEnvVar on unknown."""
    def _sub(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in pool:
            raise MissingEnvVar(name, in_field=in_field)
        return pool[name]
    return ENV_REF_RE.sub(_sub, s)


def expand_env_dict(d: Mapping[str, str], pool: Mapping[str, str]) -> dict[str, str]:
    """Apply expand_env_value to every value in `d`; preserves keys."""
    return {k: expand_env_value(v, pool, in_field=k) for k, v in d.items()}


def resolve_server(
    server,  # MCPServerConfig
    *,
    env_file: Path | None = None,
    base_env: Mapping[str, str] | None = None,
) -> LaunchConfig:
    """Turn an `MCPServerConfig` into a fully-resolved `LaunchConfig`.

    - Expands `${VAR}` in env values against {.env, os.environ} pool.
    - Leaves command + args literal (no expansion there for now).
    """
    pool = resolved_env_pool(env_file=env_file, base_env=base_env)
    expanded = expand_env_dict(server.env, pool)
    return LaunchConfig(
        server_id=server.id,
        command=server.command,
        args=list(server.args),
        env=expanded,
    )
