"""Agent-callable onboard ↔ network-SaaS provider upgrade (Issue #11).

Default is onboard (local) LLM / TTS / STT / detect. One conv tool,
``provider_mode``, switches what *can* switch:

  * ``mode=upgrade`` — TTS to network (Breeze hint + sarcastic instructions)
    and LLM toward CONVERSATION_BACKEND/OPENAI_BASE_URL when each is
    configured and look-only reachable. STT and detect have no SaaS target
    in tree: they stay onboard with an explicit deviation (no silent
    half-upgrade).
  * ``mode=downgrade`` — restore piper + huggingface onboard defaults.
  * ``mode=status`` — report persisted + live per-feature dict.

Installed for a folded conv session the same way as ``desk_ping``
(``install_saas_upgrade_tool`` / ``remove_saas_upgrade_tool``). No secrets
are written to the provider-mode file, logs, or tool results — env KEY
NAMES and hostnames only.

Look-only reachability is a TCP connect to host:port (no HTTP, no auth).
"""

from __future__ import annotations

import logging
import os
import socket
from typing import Any, Callable, Dict
from urllib.parse import urlparse

from ..core.provider_mode import (
    BREEZE_MODEL_HINT,
    DETECT_DEVIATION,
    ONBOARD_LLM_BACKEND,
    SARCASTIC_INSTRUCTIONS,
    STT_DEVIATION,
    apply_persisted_session,
    compute_overall,
    default_state,
    load,
    save,
)
from ..tts.engines import (
    DEFAULT_ENGINE,
    NETWORK_INSTRUCTIONS_ENV,
    NETWORK_KEY_ENV,
    NETWORK_MODEL_ENV,
    NETWORK_URL_ENV,
    resolve_network_env,
    set_selection,
)

log = logging.getLogger("conscious.conv_saas")

TOOL_NAME = "provider_mode"

_DESCRIPTION = (
    "Switch LLM/TTS/STT/detect between onboard (local) defaults and network "
    "SaaS. Call with mode=upgrade to move configured, reachable features to "
    "network (TTS uses Breeze when hinted, sarcastic speaking style). Call "
    "mode=downgrade to restore piper TTS and huggingface LLM. Call mode=status "
    "to report per-feature state. Features without a SaaS target stay onboard "
    "and are reported; nothing is upgraded silently."
)

_PARAMETERS_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "mode": {
            "type": "string",
            "enum": ["upgrade", "downgrade", "status"],
            "description": (
                "upgrade: switch configured SaaS features to network. "
                "downgrade: restore onboard defaults. "
                "status: report current per-feature mode."
            ),
        },
    },
    "required": ["mode"],
}

ProbeFn = Callable[[str, float], dict[str, Any]]


def look_only_host_check(url: str, timeout: float = 0.4) -> dict[str, Any]:
    """Parse *url* and TCP-connect to host:port. Never sends HTTP or auth.

    Result never includes userinfo, query, or the raw URL.
    """
    raw = (url or "").strip()
    if not raw:
        return {"ok": False, "reason": "empty_url", "look_only": True}
    parsed = urlparse(raw if "://" in raw else "https://" + raw)
    host = parsed.hostname
    if not host:
        return {"ok": False, "reason": "no_host", "look_only": True}
    scheme = (parsed.scheme or "https").lower()
    port = parsed.port or (443 if scheme == "https" else 80)
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return {
                "ok": True,
                "host": host,
                "port": port,
                "look_only": True,
            }
    except OSError as exc:
        return {
            "ok": False,
            "host": host,
            "port": port,
            "reason": type(exc).__name__,
            "look_only": True,
        }


def _stt_row() -> dict[str, Any]:
    return {
        "mode": "onboard",
        "deviation": STT_DEVIATION,
        "detail": "Wake-word/STT is on-device (pymicro/pyopen); no network STT override exists.",
    }


def _detect_row() -> dict[str, Any]:
    return {
        "mode": "onboard",
        "deviation": DETECT_DEVIATION,
        "detail": "Object detect is Haar/YOLO local only; no SaaS detect endpoint in tree.",
    }


def _tts_onboard(*, detail: str, configured: bool = False,
                 reachable: bool | None = None) -> dict[str, Any]:
    row: dict[str, Any] = {
        "mode": "onboard",
        "engine": DEFAULT_ENGINE,
        "configured": configured,
        "detail": detail,
    }
    if reachable is not None:
        row["reachable"] = reachable
    return row


def _llm_onboard(*, detail: str, configured: bool = False,
                 reachable: bool | None = None) -> dict[str, Any]:
    row: dict[str, Any] = {
        "mode": "onboard",
        "backend": ONBOARD_LLM_BACKEND,
        "configured": configured,
        "restart_required": False,
        "detail": detail,
    }
    if reachable is not None:
        row["reachable"] = reachable
    return row


def _llm_saas_inputs() -> dict[str, Any]:
    """Whether a network LLM is configured. Never returns secret values."""
    backend = (os.environ.get("CONVERSATION_BACKEND") or "").lower().strip()
    base = (
        (os.environ.get("OPENAI_BASE_URL") or "").strip()
        or (os.environ.get("OPENAI_API_BASE") or "").strip()
    )
    key_set = bool((os.environ.get("OPENAI_API_KEY") or "").strip())
    if backend == "gemini":
        return {
            "configured": True,
            "backend": "gemini",
            "base_url_set": bool(base),
            "key_set": key_set,
            "probe_url": base,
        }
    if base:
        return {
            "configured": True,
            "backend": "openai" if backend in ("", "huggingface", "openai") else backend,
            "base_url_set": True,
            "key_set": key_set,
            "probe_url": base,
        }
    if backend == "openai":
        # This tree is LiteLLM-only — refuse implied api.openai.com.
        return {
            "configured": False,
            "backend": ONBOARD_LLM_BACKEND,
            "base_url_set": False,
            "key_set": key_set,
            "probe_url": "",
            "detail": (
                "CONVERSATION_BACKEND=openai but OPENAI_BASE_URL is not set "
                "(LiteLLM-only; will not default to api.openai.com)"
            ),
        }
    return {
        "configured": False,
        "backend": ONBOARD_LLM_BACKEND,
        "base_url_set": False,
        "key_set": key_set,
        "probe_url": "",
        "detail": "no CONVERSATION_BACKEND saas target and OPENAI_BASE_URL not set",
    }


def _upgrade_tts(probe: ProbeFn) -> dict[str, Any]:
    url = resolve_network_env(NETWORK_URL_ENV)
    key = resolve_network_env(NETWORK_KEY_ENV)
    if not url or not key:
        missing = []
        if not url:
            missing.append(NETWORK_URL_ENV)
        if not key:
            missing.append(NETWORK_KEY_ENV)
        return _tts_onboard(
            configured=False,
            detail=("network TTS not configured; set " + " and ".join(missing)),
        )
    reach = probe(url, 0.4)
    if not reach.get("ok"):
        reason = reach.get("reason") or "unreachable"
        host = reach.get("host") or "(no host)"
        return _tts_onboard(
            configured=True,
            reachable=False,
            detail=f"network TTS host {host} not reachable ({reason}); left onboard",
        )
    set_selection("network")
    os.environ[NETWORK_INSTRUCTIONS_ENV] = SARCASTIC_INSTRUCTIONS
    existing_model = resolve_network_env(NETWORK_MODEL_ENV).strip()
    breeze_applied = False
    if existing_model:
        model_hint = existing_model
    else:
        os.environ[NETWORK_MODEL_ENV] = BREEZE_MODEL_HINT
        model_hint = BREEZE_MODEL_HINT
        breeze_applied = True
    return {
        "mode": "saas",
        "engine": "network",
        "configured": True,
        "reachable": True,
        "host": reach.get("host"),
        "model_hint": model_hint,
        "instructions": SARCASTIC_INSTRUCTIONS,
        "breeze_hint_applied": breeze_applied,
        "detail": (
            "TTS engine=network; sarcastic REACHY_TTS_NETWORK_INSTRUCTIONS applied "
            f"for session; model hint={model_hint}"
        ),
    }


def _upgrade_llm(probe: ProbeFn) -> dict[str, Any]:
    info = _llm_saas_inputs()
    if not info["configured"]:
        return _llm_onboard(
            configured=False,
            detail=str(info.get("detail") or "network LLM not configured"),
        )
    if not info["key_set"] and info["backend"] == "openai":
        return _llm_onboard(
            configured=False,
            detail="OPENAI_BASE_URL set but OPENAI_API_KEY is not; left onboard",
        )
    probe_url = info.get("probe_url") or ""
    reachable: bool | None
    reach_detail = ""
    if probe_url:
        reach = probe(probe_url, 0.4)
        reachable = bool(reach.get("ok"))
        if not reachable:
            host = reach.get("host") or "(no host)"
            reason = reach.get("reason") or "unreachable"
            return _llm_onboard(
                configured=True,
                reachable=False,
                detail=f"LLM host {host} not reachable ({reason}); left onboard",
            )
        reach_detail = f"host {reach.get('host')} look-only ok"
    else:
        reachable = None
        reach_detail = "no URL to probe (gemini / no OPENAI_BASE_URL)"

    backend = info["backend"]
    os.environ["CONVERSATION_BACKEND"] = backend
    os.environ["BACKEND_PROVIDER"] = backend
    return {
        "mode": "saas",
        "backend": backend,
        "configured": True,
        "reachable": True if reachable is None else reachable,
        "base_url_set": bool(info.get("base_url_set")),
        "key_set": bool(info.get("key_set")),
        "restart_required": True,
        "detail": (
            f"Desired LLM backend={backend} persisted and CONVERSATION_BACKEND "
            f"applied for this process. {reach_detail}. Folded conv currently "
            "re-reads env at session start; a live realtime switch may need a "
            "process/session restart. LiteLLM catalog was not changed."
        ),
    }


def upgrade_to_saas(*, probe: ProbeFn | None = None) -> dict[str, Any]:
    """Switch every feature that is configured + reachable to network SaaS."""
    probe = probe or look_only_host_check
    tts_row = _upgrade_tts(probe)
    llm_row = _upgrade_llm(probe)
    features = {
        "tts": tts_row,
        "llm": llm_row,
        "stt": _stt_row(),
        "detect": _detect_row(),
    }
    state = default_state()
    state["features"] = features
    state["mode"] = compute_overall(features)
    if tts_row.get("mode") == "saas":
        state["tts_instructions"] = SARCASTIC_INSTRUCTIONS
        state["tts_model_hint"] = tts_row.get("model_hint")
        state["tts_breeze_hint_applied"] = bool(tts_row.get("breeze_hint_applied"))
    else:
        state["tts_instructions"] = None
        state["tts_model_hint"] = None
        state["tts_breeze_hint_applied"] = False
    if llm_row.get("mode") == "saas":
        state["llm_backend"] = llm_row.get("backend") or "openai"
    else:
        state["llm_backend"] = ONBOARD_LLM_BACKEND
    save(state)
    if tts_row.get("mode") == "saas":
        apply_persisted_session(state)
    return _result("upgrade", state)


def downgrade_to_onboard() -> dict[str, Any]:
    """Restore onboard defaults: piper TTS, huggingface LLM, clear overrides."""
    set_selection(DEFAULT_ENGINE)
    if os.environ.get(NETWORK_INSTRUCTIONS_ENV) == SARCASTIC_INSTRUCTIONS:
        os.environ.pop(NETWORK_INSTRUCTIONS_ENV, None)
    prev = load()
    if (
        prev.get("tts_breeze_hint_applied")
        and os.environ.get(NETWORK_MODEL_ENV) == BREEZE_MODEL_HINT
    ):
        os.environ.pop(NETWORK_MODEL_ENV, None)
    os.environ["CONVERSATION_BACKEND"] = ONBOARD_LLM_BACKEND
    os.environ["BACKEND_PROVIDER"] = ONBOARD_LLM_BACKEND
    state = default_state()
    state["features"]["stt"] = _stt_row()
    state["features"]["detect"] = _detect_row()
    state["features"]["tts"] = {
        "mode": "onboard",
        "engine": DEFAULT_ENGINE,
        "detail": "downgraded to piper via set_selection; network instructions override cleared",
    }
    state["features"]["llm"] = {
        "mode": "onboard",
        "backend": ONBOARD_LLM_BACKEND,
        "restart_required": True,
        "detail": (
            "LLM preference restored to huggingface. A live realtime session "
            "may need process/session restart to pick this up."
        ),
    }
    save(state)
    return _result("downgrade", state)


def provider_status() -> dict[str, Any]:
    """Persisted mode plus live TTS/LLM env flags (no secret values)."""
    state = load()
    features = dict(state.get("features") or {})
    features.setdefault("stt", _stt_row())
    features.setdefault("detect", _detect_row())
    # Live honesty: env presence, never values.
    tts = dict(features.get("tts") or {})
    tts["configured"] = bool(
        resolve_network_env(NETWORK_URL_ENV) and resolve_network_env(NETWORK_KEY_ENV)
    )
    tts["instructions_env_set"] = bool(resolve_network_env(NETWORK_INSTRUCTIONS_ENV))
    tts["model_env_set"] = bool(resolve_network_env(NETWORK_MODEL_ENV))
    features["tts"] = tts
    llm = dict(features.get("llm") or {})
    llm["conversation_backend"] = (
        os.environ.get("CONVERSATION_BACKEND") or ONBOARD_LLM_BACKEND
    )
    llm["openai_base_url_set"] = bool(
        (os.environ.get("OPENAI_BASE_URL") or os.environ.get("OPENAI_API_BASE") or "").strip()
    )
    llm["openai_api_key_set"] = bool((os.environ.get("OPENAI_API_KEY") or "").strip())
    features["llm"] = llm
    state = dict(state)
    state["features"] = features
    state["mode"] = compute_overall(features)
    return _result("status", state)


def _result(action: str, state: dict[str, Any]) -> dict[str, Any]:
    features = state.get("features") or {}
    overall = state.get("mode") or compute_overall(features)
    partial = action == "upgrade" and overall != "saas"
    return {
        "status": "partial" if partial else "ok",
        "action": action,
        "mode": overall,
        "features": features,
        "tts_instructions": state.get("tts_instructions"),
        "tts_model_hint": state.get("tts_model_hint"),
        "llm_backend": state.get("llm_backend") or ONBOARD_LLM_BACKEND,
        "downgrade": (
            "Call provider_mode with mode=downgrade (or downgrade_to_onboard) "
            "to restore piper TTS and huggingface LLM onboard defaults."
        ),
        "deviations": {
            "stt": STT_DEVIATION,
            "detect": DETECT_DEVIATION,
        },
    }


def run_provider_mode(mode: str, *, probe: ProbeFn | None = None) -> dict[str, Any]:
    action = (mode or "status").strip().lower()
    if action in ("upgrade", "upgrade_to_saas"):
        return upgrade_to_saas(probe=probe)
    if action in ("downgrade", "downgrade_to_onboard", "onboard"):
        return downgrade_to_onboard()
    if action in ("status", "get", "show"):
        return provider_status()
    return {
        "status": "error",
        "detail": "mode must be upgrade, downgrade, or status",
        "action": action,
    }


class ProviderModeTool:
    """Conv-compatible tool: upgrade/downgrade/status for provider mode."""

    name = TOOL_NAME
    description = _DESCRIPTION
    parameters_schema = _PARAMETERS_SCHEMA

    def spec(self) -> Dict[str, Any]:
        return {
            "type": "function",
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters_schema,
        }

    async def __call__(self, deps: Any = None, **kwargs: Any) -> Dict[str, Any]:
        mode = str(kwargs.get("mode") or "status")
        try:
            result = run_provider_mode(mode)
        except Exception:
            log.exception("provider_mode: %s failed", mode)
            return {"status": "error", "detail": "provider_mode failed", "action": mode}
        log.info(
            "provider_mode action=%s overall=%s tts=%s llm=%s",
            result.get("action"),
            result.get("mode"),
            (result.get("features") or {}).get("tts", {}).get("mode"),
            (result.get("features") or {}).get("llm", {}).get("mode"),
        )
        return result


def install_saas_upgrade_tool(tool: ProviderModeTool | None = None):
    """Add ``provider_mode`` to conv's registry for this session."""
    try:
        import reachy_mini_conversation_app.tools.core_tools as core
    except Exception:
        log.debug(
            "conv core_tools not importable — provider_mode install skipped",
            exc_info=True,
        )
        return None
    try:
        tool = tool or ProviderModeTool()
        saved_tools = dict(core.ALL_TOOLS)
        saved_specs = list(core.ALL_TOOL_SPECS)
        core.ALL_TOOLS = {**core.ALL_TOOLS, TOOL_NAME: tool}
        specs = [s for s in core.ALL_TOOL_SPECS if s.get("name") != TOOL_NAME]
        specs.append(tool.spec())
        core.ALL_TOOL_SPECS = specs
        log.info("installed conv provider_mode tool; tools now: %s",
                 sorted(core.ALL_TOOLS))
        return (saved_tools, saved_specs)
    except Exception:
        log.exception("provider_mode install failed (non-fatal)")
        return None


def remove_saas_upgrade_tool(token) -> None:
    if token is None:
        return
    try:
        import reachy_mini_conversation_app.tools.core_tools as core
        saved_tools, saved_specs = token
        core.ALL_TOOLS = saved_tools
        core.ALL_TOOL_SPECS = saved_specs
        log.info("removed conv provider_mode tool")
    except Exception:
        log.debug("provider_mode remove failed (non-fatal)", exc_info=True)
