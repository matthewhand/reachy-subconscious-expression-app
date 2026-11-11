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

and we parse a small JSON verdict. The request asks a FIXED set of
yes/no questions via ``response_format`` (OpenAI ``json_schema`` by
default; ``json_object`` for backends that ignore schema) so each
answer is a boolean — one token of meaning per question, many
questions in one call:

    {"person": true, "holding_weapon": false, "multiple_people": false}

True keys become the verdict ``labels``. The older
``{"labels": [...], "description": "..."}`` shape is still accepted.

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

VISION_LLM_URL_ENV = "VISION_LLM_URL"      # base URL, e.g. https://api.openai.com/v1
VISION_LLM_MODEL_ENV = "VISION_LLM_MODEL"  # e.g. "gpt-4o-mini", "llava"
VISION_LLM_KEY_ENV = "VISION_LLM_KEY"      # Bearer (optional — a LAN Ollama needs none)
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

# Completion budget. Reasoning models (Qwen3-class) spend tokens on
# ``reasoning_content`` first; too small a cap yields empty ``content``.
_MAX_TOKENS_ENV = "REACHY_VISION_DEEPPASS_MAX_TOKENS"
_MAX_TOKENS_DEFAULT = 256

# ``json_schema`` is the OpenAI-shaped default (strict booleans). Some
# OpenAI-compat proxies accept the field but do not constrain the model
# (the local auxiliary box needs ``json_object``). Env-tunable.
_RESPONSE_FORMAT_ENV = "REACHY_VISION_RESPONSE_FORMAT"
_RESPONSE_FORMAT_DEFAULT = "json_schema"

# Indoor-security yes/no questions. Reachy Mini is a room sentry, not a
# wildlife cam: we ask about people, a weapon in hand, and a group.
# Operator-extendable via REACHY_VISION_QUESTIONS (comma-separated).
_QUESTIONS_ENV = "REACHY_VISION_QUESTIONS"
DEFAULT_QUESTIONS: tuple[str, ...] = (
    "person", "holding_weapon", "multiple_people",
)
QUESTION_HINTS: dict[str, str] = {
    "person": "true iff at least one human is visible",
    "holding_weapon": (
        "true iff a visible person is holding a weapon "
        "(firearm, knife, bat, or similar)"
    ),
    "multiple_people": "true iff two or more people are visible",
}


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
    raw = resolve_env(_TIMEOUT_ENV)
    try:
        v = float(raw) if raw else _TIMEOUT_DEFAULT
    except (TypeError, ValueError):
        return _TIMEOUT_DEFAULT
    return v if v > 0 else _TIMEOUT_DEFAULT


def _max_tokens() -> int:
    raw = resolve_env(_MAX_TOKENS_ENV)
    try:
        v = int(raw) if raw else _MAX_TOKENS_DEFAULT
    except (TypeError, ValueError):
        return _MAX_TOKENS_DEFAULT
    return v if v > 0 else _MAX_TOKENS_DEFAULT


def questions() -> tuple[str, ...]:
    """The yes/no questions asked of each frame (lowercase singular).

    ``REACHY_VISION_QUESTIONS`` (comma-separated) replaces the default
    ``person,holding_weapon,multiple_people`` when set. Empty / malformed
    falls back."""
    raw = resolve_env(_QUESTIONS_ENV)
    toks = tuple(
        tok.strip().lower() for tok in raw.split(",") if tok.strip()
    )
    return toks or DEFAULT_QUESTIONS


def _response_format_kind() -> str:
    raw = resolve_env(_RESPONSE_FORMAT_ENV) or _RESPONSE_FORMAT_DEFAULT
    kind = raw.strip().lower()
    return kind if kind in ("json_schema", "json_object") else _RESPONSE_FORMAT_DEFAULT


def verdict_schema(qs: "tuple[str, ...] | None" = None) -> dict[str, Any]:
    """JSON Schema for the boolean-question verdict (OpenAI strict shape)."""
    keys = list(qs or questions())
    props: dict[str, Any] = {
        k: {
            "type": "boolean",
            "description": QUESTION_HINTS.get(
                k, f"true iff {k.replace('_', ' ')} is visible"),
        }
        for k in keys
    }
    props["spoken"] = {
        "type": "string",
        "description": (
            "One short sentence the robot should say aloud (under 16 words), "
            "tailored to the facts. Empty if nobody is there."
        ),
    }
    return {
        "type": "object",
        "properties": props,
        "required": keys + ["spoken"],
        "additionalProperties": False,
    }


def _default_prompt(qs: "tuple[str, ...] | None" = None) -> str:
    keys = list(qs or questions())
    bools = ", ".join(f'"{k}": false' for k in keys)
    example = "{" + bools + ', "spoken": ""}'
    hints = "; ".join(
        f"{k}: {QUESTION_HINTS.get(k, k.replace('_', ' '))}" for k in keys
    )
    return (
        "This is an indoor home-security still. Answer the yes/no questions "
        "as JSON booleans and add one short spoken sentence the robot should "
        "say aloud (under 16 words), tailored to those facts. Ignore pets, "
        "furniture, and outdoor animals. If holding_weapon or "
        "multiple_people is true, the spoken line must mention it "
        "(e.g. 'Two people entered without permission, calling for backup.' "
        "or 'Person holding a weapon. Calling for backup.'). "
        "If nobody is there, spoken is empty. "
        + hints + " Keys must be exactly: " + ", ".join(keys) + ", spoken. "
        "Example: " + example
    )


def build_response_format(
    qs: "tuple[str, ...] | None" = None,
    *,
    kind: str | None = None,
) -> dict[str, Any]:
    """``response_format`` body: ``json_schema`` (default) or ``json_object``."""
    fmt = (kind or _response_format_kind()).strip().lower()
    if fmt == "json_object":
        return {"type": "json_object"}
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "vision_questions",
            "strict": True,
            "schema": verdict_schema(qs),
        },
    }


def is_enabled() -> bool:
    """The master enable/allow-cloud toggle. Default OFF (ships dark)."""
    raw = resolve_env(VISION_LLM_ENABLED_ENV)
    return _truthy(raw) if raw else False


@dataclass(frozen=True)
class Verdict:
    """The LLM's deep-pass verdict on one frame.

    ``labels`` are the true question keys (person / holding_weapon /
    multiple_people). ``description`` is the short spoken line for TTS
    and Slack (may be empty)."""

    labels: list[str]
    description: str = ""


def compose_alert_line(labels: "list[str] | None") -> str:
    """Deterministic spoken line from indoor-security labels.

    Used when the vision model omitted ``spoken``, and as the default
    phrasing we ask it to match. Never mentions pets."""
    labs = {str(x).strip().lower() for x in (labels or []) if x}
    armed = bool(labs & {"holding_weapon", "weapon"})
    group = "multiple_people" in labs
    person = bool(labs & {"person", "face", "body", "people"}) or armed or group
    if armed and group:
        return "Two or more people, at least one armed. Calling for backup."
    if armed:
        return "Person holding a weapon. Calling for backup."
    if group:
        return "Two people entered without permission. Calling for backup."
    if person:
        return "Someone is here without permission. Notifying the owner."
    return ""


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
        self._prompt = prompt

    # -- config ----------------------------------------------------------

    def is_configured(self) -> bool:
        """True iff the deep pass can actually run.

        Requires the master ENABLE toggle ON *and* a URL *and* a model. A KEY
        is OPTIONAL (a LAN Ollama needs none) — but if the operator set one we
        will send it. So: url + model (+ key only if the endpoint needs auth).
        """
        if not is_enabled():
            return False
        url = resolve_env(VISION_LLM_URL_ENV)
        model = resolve_env(VISION_LLM_MODEL_ENV)
        if not (url and model):
            return False
        try:
            from ..core.processing_scope import vision_request_allowed
            if not vision_request_allowed(url, model):
                return False
        except Exception:
            # Fail closed: cannot confirm the current processing scope.
            return False
        return True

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
        endpoint or public URL is needed. ``response_format`` pins the
        reply to the boolean-question schema (or ``json_object`` when the
        operator's backend does not enforce ``json_schema``)."""
        b64 = base64.b64encode(jpeg_bytes).decode("ascii")
        data_url = f"data:image/jpeg;base64,{b64}"
        qs = questions()
        return {
            "model": model,
            "max_tokens": _max_tokens(),
            "response_format": build_response_format(qs),
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": self._prompt or _default_prompt(qs)},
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
        labels = _labels_from_verdict_obj(obj)
        if labels is None:
            return None
        spoken = obj.get("spoken")
        desc = obj.get("description")
        if isinstance(spoken, str) and spoken.strip():
            description = spoken.strip()
        elif isinstance(desc, str):
            description = desc.strip()
        else:
            description = compose_alert_line(labels)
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
            from ..core.processing_scope import vision_request_allowed
            if not vision_request_allowed(url, model):
                log.error(
                    "guard.vision_llm: refuse model=%s under processing scope",
                    model,
                )
                return None
        except Exception:
            log.error(
                "guard.vision_llm: scope check failed; fail-closed (no request)"
            )
            return None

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


def _truthy_bool(val: Any) -> bool | None:
    """Accept a JSON boolean, or the common string spellings. Else None."""
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        s = val.strip().lower()
        if s in ("true", "yes", "1"):
            return True
        if s in ("false", "no", "0"):
            return False
    return None


def _labels_from_verdict_obj(obj: dict) -> "list[str] | None":
    """Turn a parsed verdict object into labels.

    * ``{"labels": ["person", "dog"]}`` — legacy list shape.
    * ``{"person": false, "dog": true}`` — boolean-question shape; true
      keys (except ``description``) become labels, in schema order when
      known, then any extra true keys.

    Returns ``None`` only when neither shape is present (so the caller
    treats the reply as unparseable). An all-false / empty-labels object
    is a valid "nothing in frame" verdict (``[]``).
    """
    raw_labels = obj.get("labels")
    if isinstance(raw_labels, list):
        seen: set[str] = set()
        labels: list[str] = []
        for item in raw_labels:
            if not isinstance(item, str):
                continue
            lab = item.strip().lower()
            if lab and lab not in seen:
                seen.add(lab)
                labels.append(lab)
        return labels

    # Boolean questions: at least one recognised key must be a boolean
    # (or boolean-ish string) or we don't claim this shape.
    known = list(questions())
    extras = [
        k for k in obj
        if k not in known
        and k not in ("description", "spoken")
        and _truthy_bool(obj.get(k)) is not None
    ]
    keys = known + extras
    found_bool = False
    labels = []
    seen: set[str] = set()
    for k in keys:
        flag = _truthy_bool(obj.get(k))
        if flag is None:
            continue
        found_bool = True
        if flag:
            lab = str(k).strip().lower()
            if lab and lab not in seen:
                seen.add(lab)
                labels.append(lab)
    return labels if found_bool else None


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
        reasoning = message.get("reasoning_content")
    except (AttributeError, IndexError, TypeError):
        return None
    text = _coerce_content(content)
    if text:
        return text
    # Reasoning models sometimes emit the JSON only in reasoning_content
    # (or spend the whole budget there). Use it as a last-resort source.
    return _coerce_content(reasoning)


def _coerce_content(content: Any) -> "str | None":
    if isinstance(content, str):
        return content if content.strip() else None
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                parts.append(part["text"])
        joined = "".join(parts)
        return joined if joined.strip() else None
    return None
