"""M16 — managed credentials for env vars the WebUI needs to write.

For day-1 we manage the user's `.env` file with a curated catalog of
"known" keys (HF_TOKEN, HA_*, OPENAI_*, REACHY_TTS_NETWORK_*, MQTT_*,
HERMES_*). The WebUI shows which are set + lets the user paste a value
+ writes the file. The running process doesn't see the new value
until restart — by design, so secret rotation is explicit.

Security stance:
  - .env is gitignored
  - file mode 0600 enforced on write
  - GET endpoints redact values to a "set / not set" badge + length hint
  - the actual secret string is never sent back to the browser

This is the "P3" milestone — appropriate for a single-user home robot;
not appropriate for multi-tenant.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable


log = logging.getLogger("credentials")


DEFAULT_ENV_FILE = Path.home() / "reachy-boot" / ".env"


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
    CredentialSpec("OPENAI_API_KEY", "OpenAI API key",
                   "Auth for the conv app's OpenAI Realtime backend.",
                   example="sk-..."),
    CredentialSpec("GEMINI_API_KEY", "Gemini API key",
                   "Auth for the conv app's Gemini Live backend.",
                   example="AIza..."),
    # Home Assistant
    CredentialSpec("HA_URL", "Home Assistant base URL",
                   "Base URL of your HA instance.", sensitive=False,
                   example="http://10.0.0.111:8123"),
    CredentialSpec("HA_TOKEN", "Home Assistant long-lived token",
                   "Bearer token for HA REST calls.",
                   example="eyJ0eXAiOiJKV1Q…"),
    # Off-device TTS
    CredentialSpec("REACHY_TTS_NETWORK_URL", "Off-device TTS URL",
                   "OpenAI-compatible /v1/audio/speech endpoint.",
                   sensitive=False, example="https://api.openai.com/v1"),
    CredentialSpec("REACHY_TTS_NETWORK_KEY", "Off-device TTS key",
                   "Bearer for the TTS endpoint.",
                   example="sk-..."),
    # MQTT
    CredentialSpec("MQTT_HOST", "MQTT broker host",
                   "Hostname for the HA-native MQTT broker (M20.5).",
                   sensitive=False, example="homeassistant.local"),
    CredentialSpec("MQTT_USERNAME", "MQTT username",
                   "Username for MQTT broker.", sensitive=False, example="reachy"),
    CredentialSpec("MQTT_PASSWORD", "MQTT password",
                   "Password for MQTT broker.", example="…"),
    # Agents
    CredentialSpec("HERMES_URL", "Hermes API URL",
                   "Base URL of the Hermes API server (M34).",
                   sensitive=False, example="http://10.0.0.30"),
    CredentialSpec("HERMES_API_KEY", "Hermes API key",
                   "Bearer for Hermes runs (optional during integration).",
                   example="…"),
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

    p.write_text("\n".join(out) + ("\n" if out else ""))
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
