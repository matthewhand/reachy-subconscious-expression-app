"""M16 — managed credentials for env vars the WebUI needs to write.

We manage the user's `.env` file with TWO surfaces:

  1. ``KNOWN_CREDENTIALS`` — a curated catalog (HF_TOKEN, HA_*, OPENAI_*,
     REACHY_TTS_NETWORK_*, MQTT_*, HERMES_*, PLEX_*). These get rich UI
     rows with descriptions, examples, sensitivity flags, display order.
  2. **Custom env vars** — any key passing :func:`is_safe_key`. The UI
     shows them in a separate "custom" section below the curated rows.
     The write path validates the key shape; values are persisted to
     the same .env file with the same atomic-write semantics.

The running process doesn't see new values until restart — by design,
so secret rotation is explicit.

Security stance:
  - .env is gitignored
  - file mode 0600 enforced on write
  - GET endpoints redact values to a "set / not set" badge + length hint
  - **Strictly write-only**: the server NEVER returns stored values to
    the browser. To verify a value the operator must overwrite it (the
    write path confirms with a length-changed response); to recover an
    old value go back to the original source. No reveal endpoint exists
    by design — the verification utility is not worth the LAN-visibility
    risk, even with localhost-gating.
  - :data:`BLOCKED_KEYS` blocks process-execution hijack vectors
    (PATH, LD_PRELOAD, etc.) from being written via this surface.

This is the "P3" milestone — appropriate for a single-user home robot;
not appropriate for multi-tenant.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable


log = logging.getLogger("credentials")


def _default_env_file() -> Path:
    """Resolve the .env file with a three-level fallback chain.

    Priority:
    1. ``REACHY_ENV_FILE`` env var — explicit override, any path.
    2. ``~/reachy-boot/.env`` if it already exists — backward compat for
       existing installs that use the reachy-boot companion repo.
    3. ``~/.config/reachy/.env`` — XDG-compliant default for fresh installs
       that do not have reachy-boot checked out.
    """
    override = os.environ.get("REACHY_ENV_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    legacy = Path.home() / "reachy-boot" / ".env"
    if legacy.exists():
        return legacy
    return Path.home() / ".config" / "reachy" / ".env"


DEFAULT_ENV_FILE = _default_env_file()


# Env-var keys must look like a normal POSIX identifier. This excludes
# leading digits, whitespace, '=', NULs, lowercase letters. We deliberately
# require uppercase: the platform-wide convention is SHOUTING_SNAKE_CASE
# for env vars, so anything else is almost certainly a typo.
_SAFE_KEY_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")

# Writing these via the WebUI could let a network attacker pivot to RCE on
# the next subprocess spawn. Refuse them even with admin auth — they are
# never something we legitimately want to set from a browser. Extend via
# :data:`REACHY_CREDENTIAL_BLOCKLIST` (comma-separated; additive only —
# the defaults always apply).
BLOCKED_KEYS: frozenset[str] = frozenset({
    # Loader / execution path hijack
    "PATH", "LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT", "DYLD_INSERT_LIBRARIES",
    "PYTHONPATH", "PYTHONSTARTUP", "PYTHONHOME", "PERL5LIB", "PERL5OPT",
    "RUBYLIB", "NODE_PATH", "NODE_OPTIONS",
    # Shell / session
    "SHELL", "BASH_ENV", "ENV", "IFS", "PS1", "PS2", "PS4", "PROMPT_COMMAND",
    # Identity / home
    "HOME", "USER", "LOGNAME", "UID", "GID", "EUID",
    # tmp / config hijack
    "TMPDIR", "TMP", "TEMP", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME",
})


def is_safe_key(key: str) -> bool:
    """Return True iff ``key`` is a safe env-var to expose via the WebUI.

    Three checks: regex shape, not in :data:`BLOCKED_KEYS`, not starting
    with a known shell-internal prefix (``BASH_``, ``ZSH_``, ``_``).
    """
    if not isinstance(key, str) or not key:
        return False
    if not _SAFE_KEY_RE.match(key):
        return False
    if key in _effective_blocklist():
        return False
    # Shell-internal prefixes — overwriting these can break the next subprocess
    # spawn or the user's interactive shell if the .env is sourced manually.
    if key.startswith(("BASH_", "ZSH_", "_")):
        return False
    return True


def _effective_blocklist() -> frozenset[str]:
    """Default blocklist plus any extras from
    ``REACHY_CREDENTIAL_BLOCKLIST`` (comma-separated). Defaults always
    apply — env can only extend, never restrict."""
    extra = os.environ.get("REACHY_CREDENTIAL_BLOCKLIST", "")
    extras = {e.strip() for e in extra.split(",") if e.strip()}
    return BLOCKED_KEYS | extras


@dataclass(frozen=True)
class CredentialSpec:
    """One known env-var slot the WebUI manages."""
    key: str
    label: str
    purpose: str
    sensitive: bool = True   # if False, the UI can show the value
    example: str = ""


# Catalog. Order = display order on the Credentials tab.
KNOWN_CREDENTIALS: tuple[CredentialSpec, ...] = (
    # LLM providers
    CredentialSpec("HF_TOKEN", "Hugging Face token",
                   "Auth for the realtime + expression LLMs on the HF router.",
                   example="hf_..."),
    CredentialSpec("OPENAI_API_KEY", "LiteLLM proxy key (OPENAI_API_KEY)",
                   "Bearer for the custom LiteLLM proxy ONLY. Never used for "
                   "HF realtime or the HF router — those take HF_TOKEN, and "
                   "sk- keys are refused there. Not an api.openai.com key.",
                   example="sk-..."),
    CredentialSpec("OPENAI_BASE_URL", "OpenAI-compatible base URL",
                   "Cloud-scope default is https://api.openai.com/v1. For a "
                   "LAN LiteLLM proxy set this (or LOCAL_LLM_URL / "
                   "REACHY_LAN_BASE_URL) to http://<lan-proxy-host>:8000/v1. "
                   "LAN/device scope never falls through to the public default.",
                   sensitive=False,
                   example="https://api.openai.com/v1"),
    CredentialSpec("GEMINI_API_KEY", "Gemini API key",
                   "Auth for the conv app's Gemini Live backend.",
                   example="AIza..."),
    CredentialSpec("LOCAL_STT_KEY", "LAN STT bearer (LOCAL_STT_KEY)",
                   "Bearer for the LAN speech-to-text boxes only. "
                   "Never send OPENAI_API_KEY to those hosts.",
                   example="stt-local-key"),
    # Home Assistant
    CredentialSpec("HA_URL", "Home Assistant base URL",
                   "Base URL of your HA instance. Unset = Home Assistant skipped.",
                   sensitive=False,
                   example="http://<ha-host>:8123"),
    CredentialSpec("HA_TOKEN", "Home Assistant long-lived token",
                   "Bearer token for HA REST calls.",
                   example="eyJ0eXAiOiJKV1Q…"),
    # Guard vision deep-pass (M99) — user-provided OpenAI-vision endpoint.
    CredentialSpec("VISION_LLM_URL", "Guard vision deep-pass URL",
                   "OpenAI-vision-compatible base URL for the guard deep pass "
                   "(OpenAI, OpenRouter, or a LAN Ollama /v1).",
                   sensitive=False, example="https://api.openai.com/v1"),
    CredentialSpec("VISION_LLM_MODEL", "Guard vision deep-pass model",
                   "Vision model name at that endpoint (e.g. gpt-4o-mini, "
                   "llava, qwen2-vl).", sensitive=False, example="gpt-4o-mini"),
    CredentialSpec("VISION_LLM_KEY", "Guard vision deep-pass key",
                   "Bearer for the deep-pass endpoint. Optional — a LAN Ollama "
                   "needs none; OpenRouter/OpenAI require one.",
                   example="sk-..."),
    CredentialSpec("REACHY_VISION_DEEPPASS_TIMEOUT_S",
                   "Guard vision deep-pass timeout (s)",
                   "Per-request ceiling for the deep-pass endpoint (default 20). "
                   "Lower it if a slow endpoint stalls the guard patrol.",
                   sensitive=False, example="20"),
    CredentialSpec("REACHY_MCP_TOOL_TIMEOUT_S",
                   "Voice→MCP tool timeout (s)",
                   "Per-call ceiling for an MCP tool (e.g. a Home Assistant "
                   "service) invoked by the live voice (default 30).",
                   sensitive=False, example="30"),
    # Off-device TTS
    CredentialSpec("REACHY_TTS_NETWORK_URL", "Off-device TTS URL",
                   "OpenAI-compatible /v1/audio/speech endpoint.",
                   sensitive=False, example="https://api.openai.com/v1"),
    CredentialSpec("REACHY_TTS_NETWORK_KEY", "Off-device TTS key",
                   "Bearer for the TTS endpoint.",
                   example="sk-..."),
    # MQTT
    CredentialSpec("MQTT_HOST", "MQTT broker host",
                   "Hostname for the MQTT broker (M20.5). Unset = JSONL queue.",
                   sensitive=False, example="<mqtt-host>"),
    CredentialSpec("MQTT_USERNAME", "MQTT username",
                   "Username for MQTT broker.", sensitive=False, example="reachy"),
    CredentialSpec("MQTT_PASSWORD", "MQTT password",
                   "Password for MQTT broker.", example="…"),
    # Agents
    CredentialSpec("HERMES_CORE_URL", "Hermes Core API URL",
                   "Base URL of the primary Hermes Core server. Unset = skipped.",
                   sensitive=False, example="http://<hermes-core-host>:8642"),
    CredentialSpec("HERMES_CORE_API_KEY", "Hermes Core API key",
                   "Bearer token for Hermes Core runs.",
                   example="…"),
    CredentialSpec("HERMES_SECONDARY_URL", "Hermes Secondary API URL",
                   "Base URL of the secondary Hermes server. Unset = skipped.",
                   sensitive=False, example="http://<hermes-secondary-host>:8642"),
    CredentialSpec("HERMES_SECONDARY_API_KEY", "Hermes Secondary API key",
                   "Bearer token for Hermes Secondary runs.",
                   example="…"),
    CredentialSpec("HERMES_URL", "Hermes Default URL (alias)",
                   "Default Hermes API URL fallback. Unset = skipped.",
                   sensitive=False, example="http://<hermes-host>:8642"),
    CredentialSpec("HERMES_API_KEY", "Hermes Default API key (alias)",
                   "Default Hermes API key fallback.",
                   example="…"),
    # Plex
    CredentialSpec("PLEX_URL", "Plex server base URL",
                   "Base URL of your Plex Media Server (no trailing /).",
                   sensitive=False, example="http://<plex-host>:32400"),
    CredentialSpec("PLEX_TOKEN", "Plex X-Plex-Token",
                   "From any Plex Web Get Info → View XML URL (after X-Plex-Token=).",
                   example="…"),
    # Slack (M95 — first Integrations-tab integration)
    CredentialSpec("SLACK_BOT_TOKEN", "Slack bot token (xoxb-)",
                   "Bot OAuth token used to POST messages + upload images to "
                   "the channel. Needs chat:write + files:write scopes.",
                   example="xoxb-…"),
    CredentialSpec("SLACK_APP_TOKEN", "Slack app token (xapp-)",
                   "App-level token, STORED for a future socket-mode / inbound "
                   "path. UNUSED for posting today — safe to leave unset.",
                   example="xapp-…"),
)


@dataclass
class CredentialStatus:
    spec: CredentialSpec
    set: bool
    length: int
    preview: str   # safe display: "(unset)" / "(set, 32 chars)" / unredacted if non-sensitive


def _unescape_double_quoted(s: str) -> str:
    """Reverse of the write-side escaping for double-quoted values.

    write_env_file escapes ``\\`` → ``\\\\`` and ``"`` → ``\\"``. Walk the
    string left-to-right so we never double-unescape (e.g. ``\\\\"`` is a
    literal backslash followed by a closing quote, NOT an escaped quote).
    """
    out: list[str] = []
    i = 0
    while i < len(s):
        ch = s[i]
        if ch == "\\" and i + 1 < len(s) and s[i + 1] in ("\\", '"'):
            out.append(s[i + 1])
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def read_env_file(path: Path | None = None) -> dict[str, str]:
    """Read a .env file (KEY=value lines) into a dict. Returns empty if absent.
    Strips matching outer quotes. Tolerates comments + blank lines.

    Double-quoted values are also un-escaped (``\\\\`` → ``\\``, ``\\"`` → ``"``)
    so that round-tripping through write_env_file is lossless.
    Single-quoted values are taken verbatim (POSIX-style, no escapes)."""
    p = path or DEFAULT_ENV_FILE
    if not p.exists():
        return {}
    out: dict[str, str] = {}
    for raw in p.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        k, _, v = line.partition("=")
        k = k.strip()
        v = v.strip()
        if v.startswith('"') and v.endswith('"') and len(v) >= 2:
            v = _unescape_double_quoted(v[1:-1])
        elif v.startswith("'") and v.endswith("'") and len(v) >= 2:
            v = v[1:-1]
        if k:
            out[k] = v
    return out


def write_env_file(updates: dict[str, str], path: Path | None = None) -> int:
    """Overlay `updates` onto the .env file and write back. Returns the count
    of keys that changed. Creates the file if it doesn't exist. Sets mode 0600.

    Lines NOT in `updates` are preserved verbatim (including comments,
    ordering, and any unknown keys). Lines in `updates` get rewritten as
    `KEY="VALUE"` for safe parsing (quotes always around the value).

    To clear a key, pass `updates[key] = ""` — the line is rewritten to
    `KEY=`. Pass `None` to remove the line entirely.

    **Rejects values containing newlines** — those break .env parsing
    irreparably. Caller should reject upstream; we raise ValueError here
    as a last-line defense.
    """
    for k, v in updates.items():
        if v is not None and ("\n" in v or "\r" in v):
            raise ValueError(
                f"value for {k!r} contains a newline; .env format can't "
                "represent multi-line values safely"
            )
    p = path or DEFAULT_ENV_FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    existing = p.read_text().splitlines() if p.exists() else []
    seen: set[str] = set()
    out: list[str] = []
    changed = 0

    for raw in existing:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            out.append(raw)
            continue
        k, _, _v_existing = stripped.partition("=")
        k = k.strip()
        if k in updates:
            new_val = updates[k]
            if new_val is None:
                # remove this key
                changed += 1
                seen.add(k)
                continue
            quoted = '"' + new_val.replace("\\", "\\\\").replace('"', '\\"') + '"' if new_val else ""
            out.append(f'{k}={quoted}')
            changed += 1
            seen.add(k)
        else:
            out.append(raw)

    # Append keys we haven't seen yet
    for k, v in updates.items():
        if k in seen or v is None:
            continue
        quoted = '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"' if v else ""
        out.append(f'{k}={quoted}')
        changed += 1

    tmp = p.with_suffix(p.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as _f:
        _f.write("\n".join(out) + ("\n" if out else ""))
        _f.flush()
        os.fsync(_f.fileno())
    tmp.replace(p)
    try:
        p.chmod(0o600)
    except Exception:
        log.warning("could not chmod .env to 0600")
    return changed


def list_credentials(env_file: Path | None = None) -> list[CredentialStatus]:
    """Return the status of every known credential. Combines current
    process env + the .env file."""
    file_env = read_env_file(env_file)
    rows: list[CredentialStatus] = []
    for spec in KNOWN_CREDENTIALS:
        val = os.environ.get(spec.key) or file_env.get(spec.key) or ""
        is_set = bool(val)
        if not is_set:
            preview = "(unset)"
        elif spec.sensitive:
            preview = f"(set, {len(val)} chars)"
        else:
            preview = val
        rows.append(CredentialStatus(
            spec=spec, set=is_set, length=len(val), preview=preview,
        ))
    return rows


def known_keys() -> set[str]:
    return {s.key for s in KNOWN_CREDENTIALS}


def list_custom_credentials(env_file: Path | None = None) -> list[CredentialStatus]:
    """Return statuses for env vars present in `.env` (or current process
    env) that are NOT covered by any :data:`KNOWN_CREDENTIALS` row AND
    pass :func:`is_safe_key`.

    Used by the WebUI's "Custom env vars" section so operators can manage
    integrations (e.g. PLEX_*, NETBOX_*, future tools) without an upstream
    spec edit. Each row is treated as `sensitive=True` since we have no
    spec hint to say otherwise — display preview uses the same "(set, N
    chars)" pattern as a known sensitive credential.
    """
    file_env = read_env_file(env_file)
    known = known_keys()
    # Merge with os.environ so vars exported via the unit's EnvironmentFile
    # but absent from the file (edge case during migrations) still surface.
    all_keys = set(file_env.keys()) | {
        k for k in os.environ.keys()
        # Limit os.environ scan to keys also present in .env OR that LOOK
        # like custom credential keys (avoid surfacing every PATH/SHELL/
        # ssh-agent slot the shell injected). The file is the canonical
        # source — os.environ adds nothing the user wrote here.
        if k in file_env
    }
    rows: list[CredentialStatus] = []
    for k in sorted(all_keys - known):
        if not is_safe_key(k):
            continue
        val = os.environ.get(k) or file_env.get(k) or ""
        is_set = bool(val)
        spec = CredentialSpec(
            key=k, label=k, purpose="(custom)", sensitive=True, example="",
        )
        preview = "(unset)" if not is_set else f"(set, {len(val)} chars)"
        rows.append(CredentialStatus(
            spec=spec, set=is_set, length=len(val), preview=preview,
        ))
    return rows


