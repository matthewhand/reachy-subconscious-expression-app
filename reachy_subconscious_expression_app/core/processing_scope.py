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
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterable, Iterator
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
    "pipecat",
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
PIPECAT_LAN_ONLY_ENV = "REACHY_PIPECAT_LAN_ONLY"
PIPECAT_ALLOW_CLOUD_ENV = "REACHY_PIPECAT_ALLOW_CLOUD"

DEVICE_LLM_URL_ENV = "REACHY_DEVICE_LLM_URL"
DEVICE_LLM_MODEL_ENV = "REACHY_DEVICE_LLM_MODEL"
DEVICE_LLM_PORT_ENV = "REACHY_DEVICE_LLM_PORT"
DEVICE_LLM_DEFAULT_PORT = 8091
DEVICE_NO_THINK_ENV = "REACHY_DEVICE_LLM_NO_THINK"
DEVICE_ENABLE_THINKING_ENV = "REACHY_DEVICE_LLM_ENABLE_THINKING"
DEVICE_FIRST_CONTENT_ENV = "REACHY_DEVICE_LLM_FIRST_CONTENT_S"
DEVICE_TOOLS_ENV = "REACHY_DEVICE_LLM_TOOLS"
DEVICE_MAX_TOKENS_ENV = "REACHY_DEVICE_LLM_MAX_TOKENS"

# Tiny default set for a 0.6B Q4 on a 4-core A72. 25 tools ~145 s to the
# first token; 5 tools ~40 s cold. Override with REACHY_DEVICE_LLM_TOOLS.
DEVICE_DEFAULT_TOOLS = ("go_to_sleep", "set_volume_preference")
DEVICE_ESSENTIAL_TOOLS = frozenset(DEVICE_DEFAULT_TOOLS)
DEVICE_TOOL_ALIASES = {
    "set_volume": "set_volume_preference",
}
DEVICE_CHAT_INSTRUCTIONS = (
    "You are Reachy, a physical robot with a body and tools. "
    "One short spoken sentence. "
    "Reply in plain spoken sentences, no markdown, lists, emoji or code. "
    "Call go_to_sleep to sleep, rest, or power down; "
    "set_volume_preference to set volume."
)
# Wake-word ``stop`` exists but its conversation hook is still unwired
# (listener M8). The local pipeline has no transcript interceptor. Do
# not add keyword matching; wire a real non-LLM path instead.
DEVICE_SLEEP_STOP_FAST_PATH = False

_CLOUD_HOST_MARKERS = (
    "openai.com", "googleapis.com", "generativelanguage",
    "anthropic.com", "huggingface.co", "hf.co", "groq.com",
    "together.ai", "openrouter.ai", "api.openai.com",
)

DEVICE_CHAT_LINE = "I can't chat offline on this robot yet."
LAN_CHAT_LINE = "I can't use a cloud chat model while I'm set to LAN only."
CLOUD_CHAT_LINE = "I can't chat right now."

_said_unavailable = False
_device_chat_depth = 0
_device_chat_lock = threading.Lock()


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


def pipecat_lan_only() -> bool:
    """Operator has verified the Pipecat runner uses LAN-only models.

    Unset / false: treat the ``pipecat`` stage as cloud egress. The live
    runner's LLM can be a cloud model behind a LAN hop (LiteLLM group
    ``tiny``). Only set ``REACHY_PIPECAT_LAN_ONLY`` after checking the
    server's models.
    """
    raw = (os.environ.get(PIPECAT_LAN_ONLY_ENV) or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def pipecat_allow_cloud() -> bool:
    """Explicit opt-in: run ``pipecat_fast`` in ``lan`` as labelled cloud egress.

    Default off. The live runner's LLM is currently a cloud model. This
    flag does **not** relabel that hop as LAN (use ``REACHY_PIPECAT_LAN_ONLY``
    only after verifying LAN-only models). Other ``lan`` stages stay
    fail-closed.
    """
    raw = (os.environ.get(PIPECAT_ALLOW_CLOUD_ENV) or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def allows_url(stage: str, url: str | None) -> bool:
    dest = classify_url(url)
    key = (stage or "").strip().lower()
    if key == "pipecat":
        if pipecat_allow_cloud():
            dest = "cloud"
            if current() == "lan":
                return True
            return allows(stage, dest)
        if not pipecat_lan_only():
            dest = "cloud"
    return allows(stage, dest)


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


def model_allowed_for_scope(model: str | None) -> bool:
    """Under lan/device, only the LAN allow-list and the on-device model.

    URL classification is ignored: a cloud alias on a LAN LiteLLM URL is
    still a cloud leak.
    """
    name = (model or "").strip()
    if not name:
        return False
    scope = current()
    if scope == "cloud":
        return True
    device = device_llm_model()
    if device and name == device:
        return scope in ("lan", "device")
    if scope == "device":
        return False
    return is_lan_alias(name)


def vision_request_allowed(url: str | None, model: str | None = None) -> bool:
    """May the vision deep-pass POST this URL/model under the current scope?

    Honours processing scope first (not only ``VISION_LLM_ENABLED``). A
    LAN URL is not enough when ``REACHY_LAN_LLM_MODELS`` is set: the
    model must be on that list or be the device model.
    """
    dest = classify_url(url)
    if not allows("vision", dest):
        return False
    scope = current()
    if scope == "cloud":
        return True
    if scope == "device":
        return dest == "device"
    allow = lan_allow_list()
    name = (model or "").strip()
    if allow and name and name not in allow and name != device_llm_model():
        return False
    return dest in ("lan", "device")


def format_chat_targets(targets: Iterable[Any]) -> str:
    """``[lan:bonsai-local, device:qwen3-0.6b]`` — no hosts."""
    parts: list[str] = []
    for t in targets or []:
        dest = getattr(t, "destination", None) or "?"
        model = getattr(t, "model", None) or "?"
        parts.append(f"{dest}:{model}")
    return "[" + ", ".join(parts) + "]"


def chat_unavailable_line() -> str:
    """Spoken line when chat cannot run. Does not call ``chat_targets``."""
    scope = current()
    if scope == "device":
        return DEVICE_CHAT_LINE
    if scope == "cloud":
        return CLOUD_CHAT_LINE
    return LAN_CHAT_LINE


def proxy_key_env_name() -> str:
    return _env(LAN_KEY_ENV_NAME) or "LOCAL_LLM_KEY"


def proxy_key() -> str:
    """Look up the proxy key via ``REACHY_LAN_PROXY_KEY_ENV``. Never log it."""
    return _env(proxy_key_env_name())


def is_proxy_url(url: str | None) -> bool:
    """True when ``url`` points at the configured LAN LiteLLM proxy host."""
    base = lan_base_url()
    if not base or not url:
        return False
    try:
        return urlparse(str(url)).netloc.lower() == urlparse(base).netloc.lower()
    except Exception:
        return False


def key_for_url(url: str | None, fallback: str | None = "") -> str:
    """Proxy key only for the proxy host; every other endpoint keeps its own.

    Never send the LAN proxy key to a cloud or third-party speech endpoint.
    """
    if is_proxy_url(url):
        return proxy_key() or (fallback or "")
    return fallback or ""


def _net_env(name: str) -> str:
    """Speak-time network TTS setting (fresh .env wins, M93)."""
    try:
        from ..tts.engines import resolve_network_env
        return (resolve_network_env(name) or "").strip()
    except Exception:
        return _env(name)


def device_llm_model() -> str:
    return _env(DEVICE_LLM_MODEL_ENV)


def device_llm_url() -> str | None:
    if not device_llm_model():
        return None
    explicit = _env(DEVICE_LLM_URL_ENV)
    if explicit:
        return explicit
    raw_port = _env(DEVICE_LLM_PORT_ENV) or str(DEVICE_LLM_DEFAULT_PORT)
    try:
        port = int(raw_port)
    except ValueError:
        port = DEVICE_LLM_DEFAULT_PORT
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
            # A private URL is not enough: a LAN LiteLLM proxy can forward
            # a cloud-backed model. Require the alias allow-list for lan.
            if dest == "device" or (dest == "lan" and is_lan_alias(local_model)):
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
        or _net_env("REACHY_TTS_NETWORK_URL")
    )
    if existing and allows_url("tts", existing):
        dest = classify_url(existing)
        if dest != "cloud" or scope == "cloud":
            out.append(ServiceTarget(
                "tts", dest, speech_endpoint_url(existing),
                _env("LOCAL_TTS_MODEL") or _net_env("REACHY_TTS_NETWORK_MODEL") or "",
                voice=_env(LAN_TTS_VOICE_ENV) or _net_env("REACHY_TTS_NETWORK_VOICE"),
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
    url, model = device_llm_url(), device_llm_model()
    if url and model:
        return ServiceTarget(
            "expression_llm", "device", chat_completions_url(url), model,
        )
    return None


def mark_device_chat(active: bool) -> None:
    """Refcount a device llama-server chat turn (single slot)."""
    global _device_chat_depth
    # The chat turn runs on the asyncio loop; the expression LLM reads this
    # from its own daemon thread, so the read-modify-write takes a lock.
    with _device_chat_lock:
        if active:
            _device_chat_depth += 1
        else:
            _device_chat_depth = max(0, _device_chat_depth - 1)


def device_chat_in_flight() -> bool:
    with _device_chat_lock:
        return _device_chat_depth > 0


def reset_device_chat_flight() -> None:
    global _device_chat_depth
    with _device_chat_lock:
        _device_chat_depth = 0


@contextmanager
def device_chat_slot(destination: str | None) -> Iterator[None]:
    """Hold the on-device chat slot while ``destination`` is ``device``."""
    use = (destination or "").strip().lower() == "device"
    if use:
        mark_device_chat(True)
    try:
        yield
    finally:
        if use:
            mark_device_chat(False)


def expression_call_allowed() -> bool:
    """False when a device chat turn owns the single llama-server slot."""
    if not device_chat_in_flight():
        return True
    try:
        t = expression_target()
    except Exception:
        # Fail closed: a chat turn holds the slot and we can't tell where
        # the expression call would go.
        return False
    return not (t is not None and t.destination == "device")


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
        ("pipecat", "lan"): "LAN-only Pipecat (operator verified)",
        ("pipecat", "cloud"): "Pipecat may use a cloud LLM",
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
    if key == "pipecat":
        if scope == "device":
            return StagePlan(key, scope, "unavailable", False, "no on-device pipecat")
        if pipecat_allow_cloud():
            return StagePlan(
                key, scope, "cloud", True,
                "Pipecat cloud egress (REACHY_PIPECAT_ALLOW_CLOUD)",
            )
        if pipecat_lan_only():
            return StagePlan(key, scope, "lan", True, "LAN-only Pipecat (operator verified)")
        if scope == "cloud":
            return StagePlan(key, scope, "cloud", True, "Pipecat may use a cloud LLM")
        return StagePlan(key, scope, "cloud", False, "Pipecat treated as cloud egress")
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


def device_thinking_enabled() -> bool:
    """Device thinking is off unless explicitly opted in."""
    if _truthy(DEVICE_ENABLE_THINKING_ENV) or _truthy("LOCAL_LLM_ENABLE_THINKING"):
        return True
    raw = _env(DEVICE_NO_THINK_ENV).lower()
    return raw in ("0", "false", "off", "no")


def no_think_fields(destination: str | None) -> dict[str, Any]:
    """Thinking-off fields. Device on by default; LAN opt-in (proxy alias)."""
    dest = (destination or "").strip().lower()
    if dest == "lan":
        if not _truthy(LAN_NO_THINK_ENV):
            return {}
        return {
            "reasoning_effort": "none",
            "allowed_openai_params": ["reasoning_effort"],
        }
    if dest == "device":
        if device_thinking_enabled():
            return {}
        # llama-server accepts both; send both so Qwen3 skips the think block.
        return {
            "reasoning_effort": "none",
            "chat_template_kwargs": {"enable_thinking": False},
        }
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


def device_tool_names() -> tuple[str, ...]:
    """Configured device tool names, defaulting to the tiny A72 set."""
    extra = _env(DEVICE_TOOLS_ENV)
    if extra:
        return tuple(p.strip() for p in extra.split(",") if p.strip())
    return DEVICE_DEFAULT_TOOLS


def device_tool_allow_list() -> frozenset[str]:
    names = set(device_tool_names())
    for alias, target in DEVICE_TOOL_ALIASES.items():
        if alias in names:
            names.add(target)
        if target in names:
            names.add(alias)
    return frozenset(names)


def _tool_name(tool: Any) -> str | None:
    if not isinstance(tool, dict):
        return None
    fn = tool.get("function")
    if isinstance(fn, dict) and fn.get("name"):
        return str(fn.get("name"))
    name = tool.get("name")
    return str(name) if name else None


def _slim_device_tool(tool: dict[str, Any]) -> dict[str, Any]:
    """Shorten the advertised schema; speaker notes and essays bust the cache."""
    item = dict(tool)
    fn = dict(item.get("function") or {})
    desc = (fn.get("description") or "").strip()
    for sep in ".!?":
        if sep in desc:
            desc = desc.split(sep, 1)[0].strip()
            break
    if len(desc) > 80:
        desc = desc[:80].rstrip()
    fn["description"] = desc
    item["function"] = fn
    return item


def filter_chat_tools(tools: list[Any], destination: str | None = None) -> list[Any]:
    dest = (destination or current()).strip().lower()
    if dest != "device":
        return list(tools)
    allow = device_tool_allow_list()
    order = {name: i for i, name in enumerate(device_tool_names())}
    for alias, target in DEVICE_TOOL_ALIASES.items():
        if alias in order and target not in order:
            order[target] = order[alias]
        if target in order and alias not in order:
            order[alias] = order[target]
    kept: list[Any] = []
    seen: set[str] = set()
    for t in tools:
        name = _tool_name(t)
        if name is None or name not in allow or name in seen:
            continue
        seen.add(name)
        kept.append(_slim_device_tool(t) if isinstance(t, dict) else t)
    kept.sort(key=lambda t: order.get(_tool_name(t) or "", 99))
    return kept


def device_system_prompt() -> str:
    """Byte-stable across turns so llama.cpp's prompt cache can hit."""
    return DEVICE_CHAT_INSTRUCTIONS


def approx_tokens(text: str) -> int:
    """Tokenizer-free estimate: max(words, chars/4)."""
    text = text or ""
    return max(len(text.split()), (len(text) + 3) // 4)


def device_max_tokens() -> int:
    raw = _env(DEVICE_MAX_TOKENS_ENV) or "60"
    try:
        n = int(raw)
    except ValueError:
        n = 60
    return max(8, min(n, 128))
