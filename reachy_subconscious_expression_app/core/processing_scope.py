"""Where Reachy may run speech, chat and side services.

One setting, three values (default ``lan``):

* ``device`` — this robot only. Chat uses an on-device OpenAI-compatible
  server when ``REACHY_DEVICE_LLM_MODEL`` is set.
* ``lan`` — on-device plus a home-LAN LiteLLM proxy (chat, STT, TTS
  aliases defined in the proxy config). Never cloud. Falls back to
  existing LAN services, then on-device options.
* ``cloud`` — today's mix (``LOCAL_LLM_*``, Hugging Face, …).

``current()`` reads a saved user-settings value first, then the process
env ``REACHY_PROCESSING_SCOPE``, then ``DEFAULT_SCOPE``. A Settings or
voice change applies on the next turn without a process restart.

A model's destination comes from its URL (loopback = device, private /
``.local`` = lan, else cloud) plus the ``REACHY_LAN_LLM_MODELS``
allow-list — not from the model name. LiteLLM alias names can be
cloud-backed; the LAN guarantee is the proxy alias plus that allow-list.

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
DEFAULT_SCOPE = "lan"
SETTING_KEY = "processing_scope"
ENV_SCOPE = "REACHY_PROCESSING_SCOPE"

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

LAN_BASE_URL_ENVS = (
    "REACHY_LAN_BASE_URL",
    "REACHY_LAN_PROXY_URL",
    "REACHY_LAN_LLM_URL",
)
LAN_LLM_MODEL_ENV = "REACHY_LAN_LLM_MODEL"
LAN_STT_MODEL_ENV = "REACHY_LAN_STT_MODEL"
LAN_TTS_MODEL_ENV = "REACHY_LAN_TTS_MODEL"
LAN_TTS_VOICE_ENV = "REACHY_LAN_TTS_VOICE"
LAN_LLM_MODELS_ENV = "REACHY_LAN_LLM_MODELS"
LAN_LLM_FALLBACK_ENV = "REACHY_LAN_LLM_FALLBACK_MODEL"
LAN_NO_THINK_ENV = "REACHY_LAN_LLM_NO_THINK"
LAN_KEY_ENV_NAME = "REACHY_LAN_PROXY_KEY_ENV"

DEVICE_LLM_URL_ENV = "REACHY_DEVICE_LLM_URL"
DEVICE_LLM_MODEL_ENV = "REACHY_DEVICE_LLM_MODEL"
DEVICE_LLM_PORT_ENV = "REACHY_DEVICE_LLM_PORT"
DEVICE_NO_THINK_ENV = "REACHY_DEVICE_LLM_NO_THINK"
DEVICE_FIRST_CONTENT_ENV = "REACHY_DEVICE_LLM_FIRST_CONTENT_S"
DEVICE_TOOLS_ENV = "REACHY_DEVICE_LLM_TOOLS"
DEVICE_MAX_TOKENS_ENV = "REACHY_DEVICE_LLM_MAX_TOKENS"

DEVICE_ESSENTIAL_TOOLS = frozenset({
    "set_mode", "go_to_sleep", "get_mode", "unlock_sleep", "stop",
})
DEVICE_CHAT_INSTRUCTIONS = (
    "You are Reachy, a small robot. Reply in one short spoken sentence. "
    "Call set_mode to sleep, rest, or stand as a statue."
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


@dataclass(frozen=True)
class ServiceTarget:
    stage: str
    destination: str  # device | lan | cloud
    url: str
    model: str
    voice: str = ""


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def _truthy(name: str) -> bool:
    return _env(name).lower() in ("1", "true", "yes", "on")


def _env_seconds(name: str, default: float, *, lo: float, hi: float) -> float:
    raw = os.environ.get(name)
    try:
        n = float(raw) if raw not in (None, "") else default
    except (TypeError, ValueError):
        n = default
    return max(lo, min(float(n), hi))


def current() -> str:
    """Live scope. Saved user choice, then env, then ``lan``."""
    try:
        from . import user_settings
        raw = user_settings.get(SETTING_KEY)
    except Exception:
        raw = None
    if raw not in (None, ""):
        v = str(raw).strip().lower()
        if v in SCOPES:
            return v
    env = _env(ENV_SCOPE).lower()
    if env in SCOPES:
        return env
    return DEFAULT_SCOPE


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


def classify_url(url: str | None) -> str:
    """``device`` / ``lan`` / ``cloud`` for an HTTP(S) URL.

    Loopback (``localhost`` / loopback addresses) → device.
    Private / link-local / ``.local`` / ``.lan`` → lan.
    Known SaaS hosts and anything else → cloud, so LAN mode cannot leak.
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
    if host in ("localhost", "::1"):
        return "device"
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_loopback:
            return "device"
        if ip.is_private or ip.is_link_local:
            return "lan"
    except ValueError:
        pass
    if host.endswith(".local") or host.endswith(".lan"):
        return "lan"
    for marker in _CLOUD_HOST_MARKERS:
        if marker in host:
            return "cloud"
    return "cloud"


def allows_url(stage: str, url: str | None) -> bool:
    return allows(stage, classify_url(url))


def openai_v1(url: str | None) -> str:
    """Normalise a base or full URL to ``…/v1`` (no trailing slash)."""
    u = (url or "").strip().rstrip("/")
    if not u:
        return ""
    for suffix in (
        "/chat/completions",
        "/audio/transcriptions",
        "/audio/speech",
    ):
        if u.endswith(suffix):
            u = u[: -len(suffix)]
            break
    if u.endswith("/v1"):
        return u
    return u + "/v1"


def chat_completions_url(base: str | None) -> str:
    v1 = openai_v1(base)
    return f"{v1}/chat/completions" if v1 else ""


def transcriptions_url(base: str | None) -> str:
    v1 = openai_v1(base)
    return f"{v1}/audio/transcriptions" if v1 else ""


def speech_endpoint_url(base: str | None) -> str:
    v1 = openai_v1(base)
    return f"{v1}/audio/speech" if v1 else ""


def lan_base_url() -> str | None:
    for name in LAN_BASE_URL_ENVS:
        v = _env(name)
        if v:
            return v
    return None


def lan_allow_list() -> frozenset[str]:
    raw = _env(LAN_LLM_MODELS_ENV)
    if not raw:
        return frozenset()
    return frozenset(p.strip() for p in raw.split(",") if p.strip())


def lan_llm_model() -> str:
    return _env(LAN_LLM_MODEL_ENV)


def is_lan_alias(model: str | None) -> bool:
    """True when ``model`` is a trusted LiteLLM LAN alias.

    If ``REACHY_LAN_LLM_MODELS`` is set, only those names count. Otherwise
    the configured ``REACHY_LAN_LLM_MODEL`` / fallback are trusted (the
    operator flag: that alias is local-only on the proxy).
    """
    name = (model or "").strip()
    if not name:
        return False
    allow = lan_allow_list()
    if allow:
        return name in allow
    return name in {
        lan_llm_model(),
        _env(LAN_LLM_FALLBACK_ENV),
        _env(LAN_STT_MODEL_ENV),
        _env(LAN_TTS_MODEL_ENV),
    }


def model_destination(model: str | None, url: str | None = None) -> str:
    """Destination from URL + allow-list, never from the model name."""
    if url:
        dest = classify_url(url)
        if dest == "cloud":
            return "cloud"
        return dest
    if is_lan_alias(model):
        return "lan"
    return "cloud"


def allows_model(stage: str, model: str | None, url: str | None = None) -> bool:
    return allows(stage, model_destination(model, url))


def proxy_key_env_name() -> str:
    return _env(LAN_KEY_ENV_NAME) or "LOCAL_LLM_KEY"


def proxy_key() -> str:
    """Look up the proxy key via ``REACHY_LAN_PROXY_KEY_ENV``. Never log it."""
    return _env(proxy_key_env_name())


def device_llm_model() -> str:
    return _env(DEVICE_LLM_MODEL_ENV)


def device_llm_url() -> str | None:
    if not device_llm_model():
        return None
    explicit = _env(DEVICE_LLM_URL_ENV)
    if explicit:
        return explicit
    raw_port = _env(DEVICE_LLM_PORT_ENV) or "8080"
    try:
        port = int(raw_port)
    except ValueError:
        port = 8080
    port = max(1, min(port, 65535))
    return f"http://localhost:{port}/v1"


def _dedupe(targets: list[ServiceTarget]) -> list[ServiceTarget]:
    seen: set[tuple[str, str]] = set()
    out: list[ServiceTarget] = []
    for t in targets:
        key = (t.url, t.model)
        if key in seen:
            continue
        seen.add(key)
        out.append(t)
    return out


def chat_targets() -> list[ServiceTarget]:
    """Ordered chat endpoints for the current scope. Never cloud in lan."""
    scope = current()
    out: list[ServiceTarget] = []
    if scope == "device":
        url, model = device_llm_url(), device_llm_model()
        if url and model:
            out.append(ServiceTarget(
                "chat_llm", "device", chat_completions_url(url), model,
            ))
        return out
    if scope == "lan":
        base = lan_base_url()
        model = lan_llm_model()
        if base and model and is_lan_alias(model):
            out.append(ServiceTarget(
                "chat_llm", "lan", chat_completions_url(base), model,
            ))
        fb = _env(LAN_LLM_FALLBACK_ENV)
        if base and fb and is_lan_alias(fb) and fb != model:
            out.append(ServiceTarget(
                "llm_fallback", "lan", chat_completions_url(base), fb,
            ))
        local_url = _env("LOCAL_LLM_URL")
        local_model = _env("LOCAL_LLM_MODEL")
        if local_url and local_model:
            dest = classify_url(local_url)
            if dest in ("lan", "device"):
                out.append(ServiceTarget(
                    "chat_llm", dest, chat_completions_url(local_url), local_model,
                ))
        d_url, d_model = device_llm_url(), device_llm_model()
        if d_url and d_model:
            out.append(ServiceTarget(
                "llm_fallback", "device", chat_completions_url(d_url), d_model,
            ))
        return _dedupe(out)
    local_url = _env("LOCAL_LLM_URL")
    primary = _env("LOCAL_LLM_MODEL")
    fallback = _env("LOCAL_LLM_FALLBACK_MODEL") or _env("LOCAL_LLM_FALLBACK")
    if local_url and primary:
        dest = classify_url(local_url)
        out.append(ServiceTarget(
            "chat_llm", dest, chat_completions_url(local_url), primary,
        ))
    if local_url and fallback and fallback != primary:
        dest = classify_url(local_url)
        out.append(ServiceTarget(
            "llm_fallback", dest, chat_completions_url(local_url), fallback,
        ))
    return _dedupe(out)


def stt_targets() -> list[ServiceTarget]:
    """HTTP STT endpoints. Device is onboard-only (empty list)."""
    scope = current()
    if scope == "device":
        return []
    out: list[ServiceTarget] = []
    base = lan_base_url()
    model = _env(LAN_STT_MODEL_ENV)
    if base and model and scope in ("lan", "cloud"):
        out.append(ServiceTarget(
            "stt", "lan", transcriptions_url(base), model,
        ))
    existing = _env("LOCAL_STT_URL") or _env("LOCAL_STT_PRIMARY")
    if existing and allows_url("stt", existing):
        dest = classify_url(existing)
        if dest != "cloud" or scope == "cloud":
            url = (
                existing if existing.rstrip("/").endswith("/audio/transcriptions")
                else transcriptions_url(existing)
            )
            out.append(ServiceTarget(
                "stt", dest, url, _env("LOCAL_STT_MODEL") or "whisper-1",
            ))
    return _dedupe(out)


def tts_targets() -> list[ServiceTarget]:
    """HTTP TTS endpoints. Device is piper/espeak (empty list)."""
    scope = current()
    if scope == "device":
        return []
    out: list[ServiceTarget] = []
    base = lan_base_url()
    model = _env(LAN_TTS_MODEL_ENV)
    if base and model and scope in ("lan", "cloud"):
        out.append(ServiceTarget(
            "tts", "lan", speech_endpoint_url(base), model,
            voice=_env(LAN_TTS_VOICE_ENV),
        ))
    existing = (
        _env("LOCAL_TTS_URL")
        or _env("REACHY_TTS_NETWORK_URL")
    )
    if existing and allows_url("tts", existing):
        dest = classify_url(existing)
        if dest != "cloud" or scope == "cloud":
            out.append(ServiceTarget(
                "tts", dest, speech_endpoint_url(existing),
                _env("LOCAL_TTS_MODEL") or _env("REACHY_TTS_NETWORK_MODEL") or "",
                voice=_env(LAN_TTS_VOICE_ENV) or _env("REACHY_TTS_NETWORK_VOICE"),
            ))
    return _dedupe(out)


def expression_target() -> ServiceTarget | None:
    scope = current()
    if scope == "cloud":
        return ServiceTarget("expression_llm", "cloud", "", "")
    if scope == "lan":
        base = lan_base_url()
        model = lan_llm_model()
        if base and model and is_lan_alias(model):
            return ServiceTarget(
                "expression_llm", "lan", chat_completions_url(base), model,
            )
        return None
    url, model = device_llm_url(), device_llm_model()
    if url and model:
        return ServiceTarget(
            "expression_llm", "device", chat_completions_url(url), model,
        )
    return None


def chat_models(primary: str | None, fallback: str | None) -> list[str]:
    """Models the chat turn may call under the current scope (order kept)."""
    if current() == "cloud":
        out: list[str] = []
        for name in (primary, fallback):
            if name and name not in out:
                out.append(name)
        return out
    return [t.model for t in chat_targets()]


def _reason_for(stage: str, dest: str) -> str:
    key = (stage, dest)
    reasons = {
        ("chat_llm", "lan"): "LiteLLM proxy alias",
        ("chat_llm", "device"): "on-device chat model",
        ("chat_llm", "cloud"): "current LiteLLM mix",
        ("llm_fallback", "lan"): "LiteLLM proxy alias",
        ("llm_fallback", "device"): "on-device chat model",
        ("llm_fallback", "cloud"): "cloud LiteLLM fallback",
        ("stt", "lan"): "LiteLLM proxy STT",
        ("stt", "device"): "onboard tiny.en",
        ("stt", "cloud"): "current STT mix",
        ("tts", "lan"): "LiteLLM proxy TTS",
        ("tts", "device"): "piper / espeak",
        ("tts", "cloud"): "current TTS mix",
        ("wake_ack", "lan"): "LiteLLM proxy TTS",
        ("wake_ack", "device"): "piper",
        ("wake_ack", "cloud"): "current TTS mix",
        ("expression_llm", "lan"): "expression via LiteLLM proxy",
        ("expression_llm", "device"): "expression via on-device model",
        ("expression_llm", "cloud"): "Hugging Face Inference",
        ("diarize", "lan"): "LAN moss / NeMo",
        ("mcp", "lan"): "home-LAN bridges",
        ("mcp", "cloud"): "current MCP mix",
    }
    return reasons.get(key, dest)


def plan(stage: str) -> StagePlan:
    """What this stage should do right now. Reasons never include hosts."""
    scope = current()
    key = (stage or "").strip().lower()
    if key in ("wake_word", "vad", "vision"):
        return StagePlan(key, scope, "device", False, "on-device only")
    if key == "stt":
        if scope == "device":
            return StagePlan(key, scope, "device", False, "onboard tiny.en")
        targets = stt_targets()
        if targets:
            t = targets[0]
            return StagePlan(key, scope, t.destination, True, _reason_for(key, t.destination))
        if scope == "cloud":
            return StagePlan(key, scope, "lan", True, "LAN STT (moss / whisper)")
        return StagePlan(key, scope, "device", False, "onboard tiny.en (LAN fallback)")
    if key == "diarize":
        if scope == "device":
            return StagePlan(key, scope, "unavailable", False, "no on-device diarize")
        return StagePlan(key, scope, "lan", True, "LAN moss / NeMo")
    if key in ("chat_llm", "llm_fallback"):
        targets = [t for t in chat_targets() if t.stage == key or key == "chat_llm"]
        if key == "llm_fallback":
            targets = [t for t in chat_targets() if t.stage == "llm_fallback"] or [
                t for t in chat_targets()[1:]
            ]
        if targets:
            t = targets[0]
            return StagePlan(
                key, scope, t.destination, True, _reason_for(key, t.destination),
            )
        if scope == "cloud":
            return StagePlan(key, scope, "cloud", True, "current LiteLLM mix")
        return StagePlan(key, scope, "unavailable", False, "no chat endpoint configured")
    if key == "expression_llm":
        t = expression_target()
        if t is None:
            return StagePlan(key, scope, "unavailable", False,
                             "no expression endpoint configured")
        return StagePlan(
            key, scope, t.destination, t.destination != "device" or bool(t.url),
            _reason_for(key, t.destination),
        )
    if key in ("tts", "wake_ack"):
        if scope == "device":
            return StagePlan(key, scope, "device", False, "piper / espeak")
        targets = tts_targets()
        if targets:
            t = targets[0]
            return StagePlan(key, scope, t.destination, True, _reason_for(key, t.destination))
        if scope == "cloud":
            return StagePlan(key, scope, "cloud", True, "current TTS mix")
        return StagePlan(key, scope, "device", False, "piper / espeak (LAN fallback)")
    if key == "mcp":
        if scope == "device":
            return StagePlan(key, scope, "unavailable", False,
                             "MCP bridges open sockets")
        if scope == "lan":
            return StagePlan(key, scope, "lan", True,
                             "home-LAN bridges; cloud URLs not inspected")
        return StagePlan(key, scope, "cloud", True, "current MCP mix")
    return StagePlan(key or "unknown", scope, "unavailable", False, "unknown stage")


def plans() -> dict[str, dict[str, str]]:
    """All stages as JSON-safe dicts for ``/state`` (no hosts)."""
    out: dict[str, dict[str, str]] = {}
    for stage in STAGES:
        p = plan(stage)
        out[stage] = {"destination": p.destination, "reason": p.reason}
    return out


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


def no_think_fields(destination: str | None) -> dict[str, Any]:
    """Optional thinking-off fields. LAN is off by default (proxy alias)."""
    dest = (destination or "").strip().lower()
    if dest == "lan":
        if not _truthy(LAN_NO_THINK_ENV):
            return {}
        return {
            "reasoning_effort": "none",
            "allowed_openai_params": ["reasoning_effort"],
        }
    if dest == "device":
        if not _truthy(DEVICE_NO_THINK_ENV):
            return {}
        return {"reasoning_effort": "none"}
    return {}


def first_content_s(destination: str | None = None) -> float:
    """First-token budget. Device defaults longer (slow prefill)."""
    dest = (destination or "").strip().lower()
    if not dest:
        targets = chat_targets()
        dest = targets[0].destination if targets else current()
    if dest == "device":
        return _env_seconds(DEVICE_FIRST_CONTENT_ENV, 25.0, lo=0.05, hi=60.0)
    return _env_seconds("LOCAL_LLM_FIRST_CONTENT_S", 12.0, lo=0.05, hi=60.0)


def device_tool_allow_list() -> frozenset[str]:
    extra = _env(DEVICE_TOOLS_ENV)
    names = set(DEVICE_ESSENTIAL_TOOLS)
    if extra:
        names.update(p.strip() for p in extra.split(",") if p.strip())
    return frozenset(names)


def filter_chat_tools(tools: list[Any], destination: str | None = None) -> list[Any]:
    dest = (destination or current()).strip().lower()
    if dest != "device":
        return list(tools)
    allow = device_tool_allow_list()
    kept: list[Any] = []
    for t in tools:
        fn = t.get("function") if isinstance(t, dict) else None
        name = (fn or {}).get("name") if isinstance(fn, dict) else None
        if name is None and isinstance(t, dict):
            name = t.get("name")
        if name in allow:
            kept.append(t)
    return kept


def device_system_prompt() -> str:
    return DEVICE_CHAT_INSTRUCTIONS


def device_max_tokens() -> int:
    raw = _env(DEVICE_MAX_TOKENS_ENV) or "64"
    try:
        n = int(raw)
    except ValueError:
        n = 64
    return max(16, min(n, 128))
