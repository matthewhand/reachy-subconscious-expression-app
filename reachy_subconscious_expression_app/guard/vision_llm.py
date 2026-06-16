"""M99 — guard vision DEEP-PASS via a user-provided LLM-vision endpoint.

The Pi is far too weak to run an LLM-class vision model locally, so the
deep pass is delegated to a CONFIGURABLE, OpenAI-vision-compatible HTTP
endpoint the operator points us at. ONE config shape covers:

  * a local **Ollama** server (its ``/v1`` OpenAI-compat surface, e.g. a
    ``llava`` / ``qwen2-vl`` model on a beefier box on the LAN),
  * **OpenRouter** (``https://openrouter.ai/api/v1``),
  * any **OpenAI-vision API** (``https://api.openai.com/v1`` with a
    ``gpt-4o``-class model),

because they all speak the same request:

    POST {base_url}/chat/completions
    Authorization: Bearer <key>            (omitted if no key configured)
    {
      "model": "<model>",
      "messages": [{"role": "user", "content": [
        {"type": "text", "text": "<prompt>"},
        {"type": "image_url",
         "image_url": {"url": "data:image/jpeg;base64,<...>"}}
      ]}]
    }

and we parse a small JSON verdict out of the assistant's reply:

    {"labels": ["person", ...], "description": "<= 12 words"}

DESIGN CONSTRAINTS (mirror the M93 network-TTS panel):
  * DEFAULT UNCONFIGURED. With no URL/model the client is a no-op:
    :meth:`is_configured` is False and :meth:`verify` returns ``None`` so
    the patrol stays detector-only. This is the safe ship-dark default.
  * Config is FILE-BACKED and re-read LIVE (fresh ~/reachy-boot/.env beats
    the stale unit-start process-env snapshot) via the same speak-time
    resolver pattern as ``tts.engines.resolve_network_env`` — a Settings
    save applies on the next deep pass with NO restart.
  * The KEY is a managed credential (set/unset + last-4, NEVER echoed).
  * Bounded timeout; EVERY failure (no httpx, network, bad JSON, HTTP
    error, timeout) is swallowed + logged and yields ``None`` — the deep
    pass simply does not happen and the patrol carries on.
  * This module NEVER opens a robot connection. Pure perception client.

SAFETY: tests must mock the HTTP client entirely — this module must never
touch a real network in CI.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

log = logging.getLogger("guard.vision_llm")


# ---- env keys (managed via the credentials family + Settings panel) -------

VISION_LLM_URL_ENV = "VISION_LLM_URL"      # base URL, e.g. http://10.0.0.30:11434/v1
VISION_LLM_MODEL_ENV = "VISION_LLM_MODEL"  # e.g. "llava", "gpt-4o-mini"
VISION_LLM_KEY_ENV = "VISION_LLM_KEY"      # Bearer (optional — Ollama needs none)
# Enable/allow-cloud master toggle. Off (default) keeps the deep pass dark
# even if a URL+model are configured — so an operator can stage config and
# only "go live" by flipping this. Stored as a plain on/1/true/yes value.
VISION_LLM_ENABLED_ENV = "VISION_LLM_ENABLED"

# The full family, in the order the Settings panel renders them.
VISION_LLM_ENV_KEYS = (
    VISION_LLM_URL_ENV, VISION_LLM_MODEL_ENV, VISION_LLM_KEY_ENV,
    VISION_LLM_ENABLED_ENV,
)

# Bounded request timeout (seconds). A deep pass that hangs must never wedge
# the patrol; env-tunable for a slow LAN model.
_TIMEOUT_ENV = "REACHY_VISION_DEEPPASS_TIMEOUT_S"
_TIMEOUT_DEFAULT = 20.0

# The prompt steering the endpoint to return a tight JSON verdict. Kept short
# (the patrol cares only about WHAT is in frame, in guard's vocabulary).
_DEFAULT_PROMPT = (
    "You are a home security camera. Look at this still frame and respond with "
    "ONLY a compact JSON object, no prose, of the form "
    '{"labels": ["person", "dog", ...], "description": "<=12 words"}. '
    "Use lowercase singular labels for any person or animal you actually see "
    "(person, cat, dog, bird, etc). If you see nothing of note, return "
    '{"labels": [], "description": "nothing"}.'
)


def _truthy(raw: str) -> bool:
    return raw.strip().lower() in ("on", "1", "true", "yes")


# ---- live config resolution (M93-pattern speak-time .env re-read) ---------
#
# Why not plain os.environ: the systemd units snapshot ~/reachy-boot/.env into
# the process environment ONCE at unit start (EnvironmentFile=). The Settings
# panel writes new values into that file while the guardian keeps running, so
# an os.environ lookup would keep serving the stale unit-start snapshot until a
# restart — and the whole point of the panel is "save, then it's live". So we
# re-read the file fresh (mtime-cached so the hot path is one stat()), and a
# value PRESENT in the file wins even when empty (an explicit live clear).
# Precedence, highest first: fresh .env  >  process env.

_boot_env_cache: tuple[Path, int, dict[str, str]] | None = None


def _boot_env() -> dict[str, str]:
    """Parsed ~/reachy-boot/.env (or {} if absent/unreadable), mtime-cached.

    Resolves ``credentials.DEFAULT_ENV_FILE`` per call (not at import) so test
    fixtures that monkeypatch the constant are honoured — mirrors
    ``tts.engines._boot_env`` exactly."""
    global _boot_env_cache
    from ..core import credentials
    path = credentials.DEFAULT_ENV_FILE
    try:
        st = path.stat()
    except OSError:
        _boot_env_cache = None
        return {}
    cached = _boot_env_cache
    if cached is not None and cached[0] == path and cached[1] == st.st_mtime_ns:
        return cached[2]
    try:
        parsed = credentials.read_env_file(path)
    except Exception:  # noqa: BLE001 — a half-written .env must not break the deep pass
        log.warning("could not parse %s; using process env only", path, exc_info=True)
        _boot_env_cache = None
        return {}
    _boot_env_cache = (path, st.st_mtime_ns, parsed)
    return parsed


def resolve_env(name: str) -> str:
    """Effective value for one VISION_LLM_* key.

    Precedence: fresh .env read (Settings-saved values, applies without
    restart) > process env (unit-start snapshot / dev-shell export). Returns
    "" when unset anywhere."""
    env = _boot_env()
    if name in env:
        return env[name]
    return os.environ.get(name, "")


def _timeout_s() -> float:
    raw = os.environ.get(_TIMEOUT_ENV)
    try:
        v = float(raw) if raw is not None else _TIMEOUT_DEFAULT
    except (TypeError, ValueError):
        return _TIMEOUT_DEFAULT
    return v if v > 0 else _TIMEOUT_DEFAULT


def is_enabled() -> bool:
    """The master enable/allow-cloud toggle. Default OFF (ships dark)."""
    raw = resolve_env(VISION_LLM_ENABLED_ENV)
    return _truthy(raw) if raw else False


@dataclass(frozen=True)
class Verdict:
    """The LLM's deep-pass verdict on one frame.

    ``labels`` are lowercase singular nouns (person/cat/dog/...). ``description``
    is a short (<=12 word) free-text caption (may be empty)."""

    labels: list[str]
    description: str = ""


class VisionLLMClient:
    """Configurable OpenAI-vision-compatible deep-pass client.

    Reads URL + model + key (+ enable) via the live resolver so a Settings
    save applies without restart. DEFAULT UNCONFIGURED: with no URL/model,
    :meth:`is_configured` is False and :meth:`verify` is a no-op returning
    ``None``. Every failure is swallowed + logged -> ``None``.

    The HTTP client (``httpx``) is imported lazily inside :meth:`verify` and
    is fully mockable in tests (tests monkeypatch ``httpx.post``); this class
    never touches a real network on its own.
    """

    def __init__(self, *, prompt: str | None = None) -> None:
        self._prompt = prompt or _DEFAULT_PROMPT

    # -- config ----------------------------------------------------------

    def is_configured(self) -> bool:
        """True iff the deep pass can actually run.

        Requires the master ENABLE toggle ON *and* a URL *and* a model. A KEY
        is OPTIONAL (a LAN Ollama needs none) — but if the operator set one we
        will send it. So: url + model (+ key only if the endpoint needs auth).
        """
        if not is_enabled():
            return False
        return bool(resolve_env(VISION_LLM_URL_ENV)
                    and resolve_env(VISION_LLM_MODEL_ENV))

    def status(self) -> dict:
        """Effective config for the Settings panel.

        SECURITY: the KEY value itself is NEVER included — only set/length and,
        for keys long enough that the hint can't reconstruct a meaningful
        fraction of the secret (>= 8 chars), the last 4 characters."""
        key = resolve_env(VISION_LLM_KEY_ENV)
        return {
            "url": resolve_env(VISION_LLM_URL_ENV),
            "model": resolve_env(VISION_LLM_MODEL_ENV),
            "enabled": is_enabled(),
            "key_set": bool(key),
            "key_length": len(key),
            "key_last4": key[-4:] if len(key) >= 8 else "",
            "configured": self.is_configured(),
        }

    # -- request shaping (pure, testable without a network) --------------

    def build_payload(self, jpeg_bytes: bytes, *, model: str) -> dict[str, Any]:
        """Build the OpenAI-vision ``/chat/completions`` request body.

        The frame is embedded as a base64 ``data:image/jpeg;base64,...`` URL —
        the universal OpenAI-vision image-passing convention, so no upload
        endpoint or public URL is needed."""
        b64 = base64.b64encode(jpeg_bytes).decode("ascii")
        data_url = f"data:image/jpeg;base64,{b64}"
        return {
            "model": model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": self._prompt},
                        {"type": "image_url", "image_url": {"url": data_url}},
                    ],
                }
            ],
        }

    # -- verdict parsing (pure) ------------------------------------------

    def parse_verdict(self, content: str) -> "Verdict | None":
        """Parse a ``Verdict`` out of the assistant reply text.

        Tolerant: the model may wrap the JSON in prose or a ```json fence``` —
        we extract the first ``{...}`` object and parse that. Labels are
        lowercased/stripped/deduped (order-preserving); a non-list ``labels``
        or unparseable content yields ``None`` (treated as "no verdict")."""
        if not content:
            return None
        obj = _extract_json_object(content)
        if obj is None:
            return None
        raw_labels = obj.get("labels")
        if not isinstance(raw_labels, list):
            return None
        seen: set[str] = set()
        labels: list[str] = []
        for item in raw_labels:
            if not isinstance(item, str):
                continue
            lab = item.strip().lower()
            if lab and lab not in seen:
                seen.add(lab)
                labels.append(lab)
        desc = obj.get("description")
        description = desc.strip() if isinstance(desc, str) else ""
        return Verdict(labels=labels, description=description)

    # -- the deep pass (network; mocked in tests) ------------------------

    def verify(self, jpeg_bytes: bytes) -> "Verdict | None":
        """Run the deep pass on one JPEG frame. Returns a ``Verdict`` or ``None``.

        ``None`` whenever the deep pass cannot/should not happen: unconfigured,
        no frame, httpx unavailable, network/HTTP/timeout error, or an
        unparseable reply. NEVER raises — the caller (patrol) treats ``None``
        as "no deep pass this frame" and stays on the detector verdict."""
        if not self.is_configured():
            return None
        if not jpeg_bytes:
            return None

        url = resolve_env(VISION_LLM_URL_ENV).rstrip("/")
        model = resolve_env(VISION_LLM_MODEL_ENV)
        key = resolve_env(VISION_LLM_KEY_ENV)

        try:
            import httpx
        except Exception as e:  # noqa: BLE001
            log.warning("guard.vision_llm: httpx unavailable, deep pass disabled: %s", e)
            return None

        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        payload = self.build_payload(jpeg_bytes, model=model)

        try:
            r = httpx.post(
                f"{url}/chat/completions",
                headers=headers,
                json=payload,
                timeout=_timeout_s(),
            )
            r.raise_for_status()
            body = r.json()
        except Exception as e:  # noqa: BLE001 — every failure -> no deep pass
            log.warning("guard.vision_llm: deep-pass request failed (%s) — skipping", e)
            return None

        content = _extract_message_content(body)
        if content is None:
            log.warning("guard.vision_llm: deep-pass reply had no message content — skipping")
            return None
        verdict = self.parse_verdict(content)
        if verdict is None:
            log.warning("guard.vision_llm: deep-pass reply was not parseable JSON — skipping")
        return verdict


# ---------------------------------------------------------------------------
# Helpers (pure)
# ---------------------------------------------------------------------------

# Matches the first balanced-ish {...} block. We deliberately keep this simple
# (first '{' to the LAST '}') and lean on json.loads to validate — vision
# models reliably emit one object, optionally fenced or prefaced.
_JSON_OBJ_RE = re.compile(r"\{.*\}", re.DOTALL)


def _extract_json_object(text: str) -> "dict | None":
    """Best-effort: pull the first JSON object out of ``text`` and parse it."""
    # Fast path: the whole thing is JSON.
    stripped = text.strip()
    try:
        obj = json.loads(stripped)
        return obj if isinstance(obj, dict) else None
    except (ValueError, TypeError):
        pass
    m = _JSON_OBJ_RE.search(text)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
    except (ValueError, TypeError):
        return None
    return obj if isinstance(obj, dict) else None


def _extract_message_content(body: dict) -> "str | None":
    """Pull ``choices[0].message.content`` out of an OpenAI chat response.

    Handles the common shapes: a plain string content, or a list of content
    parts (some servers return ``[{"type":"text","text":...}]``). Returns
    ``None`` on any structural surprise rather than raising."""
    try:
        choices = body.get("choices") or []
        if not choices:
            return None
        message = choices[0].get("message") or {}
        content = message.get("content")
    except (AttributeError, IndexError, TypeError):
        return None
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                parts.append(part["text"])
        return "".join(parts) if parts else None
    return None
