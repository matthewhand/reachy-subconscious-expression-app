"""Where Reachy may run speech, chat and side services.

One setting, three values (default ``cloud`` — current behaviour):

* ``device`` — this robot only. No outbound calls for audio, text or LLM.
* ``lan`` — on-device plus home-LAN services. No cloud models.
* ``cloud`` — today's mix (LAN hubs, LiteLLM, Hugging Face, …).

Every stage asks :func:`allows` / :func:`plan` here instead of scattering
ifs. ``current()`` reads the user-settings file live (mtime cache), so a
Settings or voice change applies on the next turn without a process
restart. Switching the conversation *backend class* (Hugging Face
Realtime vs local pipeline) still takes effect at the next hang-up /
new chat — documented below.

No hosts, secrets or device home paths live here.
"""

from __future__ import annotations

import ipaddress
import logging
import os
from dataclasses import dataclass
from typing import Any, Iterable
from urllib.parse import urlparse

log = logging.getLogger("processing_scope")

SCOPES = ("device", "lan", "cloud")
DEFAULT_SCOPE = "cloud"
SETTING_KEY = "processing_scope"

STAGES = (
    "wake_word",
    "vad",
    "stt",
    "diarize",
    "chat_llm",
    "llm_fallback",
    "expression_llm",
    "tts",
    "wake_ack",
    "vision",
    "mcp",
)

# Model ids that LiteLLM (or similar) would send off-LAN.
_CLOUD_MODEL_MARKERS = (
    "gemini", "gpt-", "gpt4", "gpt-4", "gpt-3", "claude", "openai",
    "groq", "o1-", "o3-", "o4-", "command-r", "sonar",
)
_CLOUD_HOST_MARKERS = (
    "openai.com", "googleapis.com", "generativelanguage",
    "anthropic.com", "huggingface.co", "hf.co", "groq.com",
    "together.ai", "openrouter.ai", "api.openai.com",
)

DEVICE_CHAT_LINE = "I can't chat offline on this robot yet."
LAN_CHAT_LINE = "I can't use a cloud chat model while I'm set to LAN only."

_said_unavailable = False


@dataclass(frozen=True)
class StagePlan:
    stage: str
    scope: str
    destination: str  # device | lan | cloud | unavailable
    allow_http: bool
    reason: str


def current() -> str:
    """Live scope. Unset / invalid → ``cloud`` (deploy default)."""
    try:
        from . import user_settings
        raw = user_settings.get(SETTING_KEY)
    except Exception:
        raw = None
    if raw in (None, ""):
        return DEFAULT_SCOPE
    v = str(raw).strip().lower()
    return v if v in SCOPES else DEFAULT_SCOPE


def normalize(scope: str | None) -> str | None:
    """``device`` / ``lan`` / ``cloud``, or the live scope for ``current``."""
    if scope is None:
        return None
    v = str(scope).strip().lower()
    if v == "current":
        return current()
    return v if v in SCOPES else None


def set_scope(value: Any) -> str:
    """Validate and persist. Returns the stored scope."""
    from . import user_settings
    v = user_settings.set_value(SETTING_KEY, value)
    reset_unavailable_notice()
    log.info("processing_scope=%s", v)
    return str(v)


def allows(stage: str, destination: str) -> bool:
    """May ``stage`` use a resource that lives at ``destination``?

    On-device is always allowed. LAN is allowed in ``lan`` and ``cloud``.
    Cloud is allowed only in ``cloud``.
    """
    dest = (destination or "").strip().lower()
    if dest == "device":
        return True
    scope = current()
    if dest == "lan":
        return scope in ("lan", "cloud")
    if dest == "cloud":
        return scope == "cloud"
    return False


def model_destination(model: str | None) -> str:
    """``lan`` unless the model id is a known cloud alias."""
    raw = (model or "").strip().lower()
    if not raw:
        return "lan"
    for marker in _CLOUD_MODEL_MARKERS:
        if marker in raw:
            return "cloud"
    return "lan"


def classify_url(url: str | None) -> str:
    """``device`` / ``lan`` / ``cloud`` for an HTTP(S) URL.

    Private / link-local / ``.local`` / localhost → LAN. Known SaaS hosts
    → cloud. Anything else is treated as cloud so LAN-only mode cannot
    leak to an unclassified public host.
    """
    raw = (url or "").strip()
    if not raw:
        return "device"
    try:
        parsed = urlparse(raw if "://" in raw else f"http://{raw}")
    except Exception:
        return "cloud"
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return "cloud"
    if host in ("localhost", "127.0.0.1", "::1"):
        return "lan"
    if host.endswith(".local") or host.endswith(".lan"):
        return "lan"
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local:
            return "lan"
    except ValueError:
        pass
    for marker in _CLOUD_HOST_MARKERS:
        if marker in host:
            return "cloud"
    return "cloud"


def allows_url(stage: str, url: str | None) -> bool:
    return allows(stage, classify_url(url))


def allows_model(stage: str, model: str | None) -> bool:
    return allows(stage, model_destination(model))


def chat_models(primary: str | None, fallback: str | None) -> list[str]:
    """Models the chat turn may call under the current scope (order kept)."""
    out: list[str] = []
    for name, stage in ((primary, "chat_llm"), (fallback, "llm_fallback")):
        if not name:
            continue
        if allows_model(stage, name) and name not in out:
            out.append(name)
    return out


def plan(stage: str) -> StagePlan:
    """What this stage should do right now."""
    scope = current()
    key = (stage or "").strip().lower()
    if key in ("wake_word", "vad", "vision"):
        return StagePlan(key, scope, "device", False, "on-device only")
    if key == "stt":
        if scope == "device":
            return StagePlan(key, scope, "device", False, "onboard tiny.en")
        return StagePlan(key, scope, "lan", True, "LAN STT (moss / whisper)")
    if key == "diarize":
        if scope == "device":
            return StagePlan(key, scope, "unavailable", False, "no on-device diarize")
        return StagePlan(key, scope, "lan", True, "LAN moss / NeMo")
    if key in ("chat_llm", "llm_fallback"):
        if scope == "device":
            return StagePlan(key, scope, "unavailable", False,
                             "no on-device chat LLM")
        if scope == "lan":
            return StagePlan(key, scope, "lan", True,
                             "LiteLLM only when the model is LAN")
        return StagePlan(key, scope, "cloud", True, "current LiteLLM mix")
    if key == "expression_llm":
        if scope == "cloud":
            return StagePlan(key, scope, "cloud", True, "Hugging Face Inference")
        return StagePlan(key, scope, "unavailable", False,
                         "expression LLM is Hugging Face (cloud); gap")
    if key in ("tts", "wake_ack"):
        if scope == "device":
            return StagePlan(key, scope, "device", False, "piper / espeak")
        if scope == "lan":
            return StagePlan(key, scope, "lan", True, "LAN hub TTS + piper")
        return StagePlan(key, scope, "cloud", True, "current TTS mix")
    if key == "mcp":
        if scope == "device":
            return StagePlan(key, scope, "unavailable", False,
                             "MCP bridges open sockets")
        if scope == "lan":
            return StagePlan(key, scope, "lan", True,
                             "home-LAN bridges; cloud URLs not inspected")
        return StagePlan(key, scope, "cloud", True, "current MCP mix")
    return StagePlan(key or "unknown", scope, "unavailable", False, "unknown stage")


def stt_mode_override() -> str | None:
    """``onboard`` in device scope; otherwise leave ``LOCAL_STT_MODE`` alone."""
    return "onboard" if current() == "device" else None


def consume_unavailable_line(stage: str = "chat_llm") -> str | None:
    """One spoken line the first time chat is unavailable. Then None."""
    global _said_unavailable
    p = plan(stage)
    if p.destination != "unavailable":
        return None
    if _said_unavailable:
        return None
    _said_unavailable = True
    line = DEVICE_CHAT_LINE if current() == "device" else LAN_CHAT_LINE
    log.warning("processing_scope=%s stage=%s — %s", current(), stage, line)
    return line


def reset_unavailable_notice() -> None:
    global _said_unavailable
    _said_unavailable = False


def filter_http_targets(stage: str, targets: Iterable[Any]) -> list[Any]:
    """Keep speech/HTTP targets whose URL is allowed for ``stage``."""
    kept: list[Any] = []
    for t in targets:
        url = getattr(t, "url", None)
        if url in (None, ""):
            if allows(stage, "device"):
                kept.append(t)
            continue
        if allows_url(stage, str(url)):
            kept.append(t)
    return kept


def prefer_local_pipeline() -> bool:
    """Hugging Face / Gemini / OpenAI realtime are cloud backends."""
    return current() in ("device", "lan")
