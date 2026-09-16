"""Persisted onboard vs network-SaaS provider mode (Issue #11).

Default is onboard (local) for LLM, TTS, STT, and object detection.
The agent-callable upgrade tool writes this file; it stores **no secrets**
(env KEY NAMES and hostnames only). Path: ``state_dir()/provider-mode.json``
unless ``REACHY_PROVIDER_MODE_FILE`` redirects it (tests / ops).

Downgrade/revert: call ``provider_mode`` with ``mode=downgrade`` (or
``downgrade_to_onboard()``). That restores TTS to piper, clears the sarcastic
network-instructions override, and sets LLM preference back to huggingface.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from typing import Any

from .state_paths import persistent_path

log = logging.getLogger("core.provider_mode")

PROVIDER_MODE_ENV = "REACHY_PROVIDER_MODE_FILE"
PROVIDER_MODE_BASENAME = "provider-mode.json"

FEATURES: tuple[str, ...] = ("llm", "tts", "stt", "detect")
DEFAULT_OVERALL = "onboard"
ONBOARD_LLM_BACKEND = "huggingface"
BREEZE_MODEL_HINT = "breeze"
SARCASTIC_INSTRUCTIONS = (
    "Speak with a dry, sarcastic tone: witty, slightly mocking, and deadpan. "
    "Never cruel."
)
STT_DEVIATION = "no SaaS STT target in tree"
DETECT_DEVIATION = "Haar/YOLO local only; no SaaS detect target in tree"

# Never persist these field names (defense in depth; writers also avoid them).
_FORBIDDEN_KEYS = frozenset({
    "key", "api_key", "token", "secret", "password", "authorization",
    "openai_api_key", "reachy_tts_network_key", "hf_token",
})

_write_lock = threading.Lock()


def mode_path() -> Path:
    """Resolve the provider-mode file at call time (honors test redirects)."""
    return persistent_path(PROVIDER_MODE_ENV, PROVIDER_MODE_BASENAME)


def _onboard_feature(name: str, **extra: Any) -> dict[str, Any]:
    row: dict[str, Any] = {"mode": "onboard", **extra}
    if name == "stt":
        row["deviation"] = STT_DEVIATION
    elif name == "detect":
        row["deviation"] = DETECT_DEVIATION
    elif name == "llm":
        row.setdefault("backend", ONBOARD_LLM_BACKEND)
    elif name == "tts":
        row.setdefault("engine", "piper")
    return row


def default_state() -> dict[str, Any]:
    """Fresh/default config: every feature onboard, no SaaS required."""
    return {
        "mode": DEFAULT_OVERALL,
        "features": {name: _onboard_feature(name) for name in FEATURES},
        "tts_instructions": None,
        "tts_model_hint": None,
        "tts_breeze_hint_applied": False,
        "llm_backend": ONBOARD_LLM_BACKEND,
    }


def _strip_forbidden(obj: Any) -> Any:
    """Drop any dict keys that look like secrets. Values are never logged."""
    if isinstance(obj, dict):
        return {
            k: _strip_forbidden(v)
            for k, v in obj.items()
            if str(k).lower() not in _FORBIDDEN_KEYS
        }
    if isinstance(obj, list):
        return [_strip_forbidden(v) for v in obj]
    return obj


def _atomic_write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def load() -> dict[str, Any]:
    """Load persisted mode, or the onboard default if missing/corrupt."""
    path = mode_path()
    try:
        if not path.exists():
            return default_state()
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            log.warning("provider-mode: %s is not a JSON object; using default", path)
            return default_state()
        state = default_state()
        state.update({k: v for k, v in raw.items() if k not in _FORBIDDEN_KEYS})
        feats = raw.get("features")
        if isinstance(feats, dict):
            merged = dict(state["features"])
            for name in FEATURES:
                row = feats.get(name)
                if isinstance(row, dict):
                    merged[name] = _strip_forbidden(row)
            state["features"] = merged
        return _strip_forbidden(state)
    except Exception:
        log.warning("provider-mode: failed to read %s; using default", path, exc_info=True)
        return default_state()


def save(state: dict[str, Any]) -> dict[str, Any]:
    """Persist a scrubbed copy of *state*. Returns what was written."""
    clean = _strip_forbidden(state if isinstance(state, dict) else default_state())
    with _write_lock:
        _atomic_write(mode_path(), clean)
    return clean


def persisted_tts_instructions() -> str | None:
    """Non-secret companion field honored by the speak path after restart."""
    raw = load().get("tts_instructions")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def persisted_tts_model_hint() -> str | None:
    """Breeze (or operator) model hint when REACHY_TTS_NETWORK_MODEL is unset."""
    raw = load().get("tts_model_hint")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def desired_llm_backend() -> str | None:
    """SaaS or local LLM backend name if upgrade persisted one; else None (onboard)."""
    state = load()
    feat = (state.get("features") or {}).get("llm") or {}
    feat_mode = str(feat.get("mode") or "").lower().strip()
    overall_mode = str(state.get("mode") or "").lower().strip()
    backend = (
        str(feat.get("backend") or state.get("llm_backend") or "")
        .lower()
        .strip()
    )
    if overall_mode == "local" or feat_mode == "local":
        if not backend or backend == ONBOARD_LLM_BACKEND:
            backend = "local"
    elif feat_mode != "saas" and backend != "local":
        return None

    if backend in ("openai", "gemini", "local"):
        return backend
    return None


def llm_saas_desired() -> bool:
    return desired_llm_backend() is not None


def apply_persisted_session(state: dict[str, Any] | None = None) -> dict[str, Any]:
    """Apply non-secret session env from persisted mode (no keys written).

    TTS sarcastic instructions and optional breeze model hint go into
    process env so ``resolve_network_env`` sees them when the boot ``.env``
    has no entry. LLM ``CONVERSATION_BACKEND`` is set when saas is persisted.
    """
    from ..tts.engines import NETWORK_INSTRUCTIONS_ENV, NETWORK_MODEL_ENV

    state = state if state is not None else load()
    applied: dict[str, Any] = {"tts_instructions": False, "tts_model_hint": False, "llm": False}

    instr = state.get("tts_instructions")
    if isinstance(instr, str) and instr.strip():
        os.environ[NETWORK_INSTRUCTIONS_ENV] = instr.strip()
        applied["tts_instructions"] = True

    hint = state.get("tts_model_hint")
    if (
        state.get("tts_breeze_hint_applied")
        and isinstance(hint, str)
        and hint.strip()
        and not (os.environ.get(NETWORK_MODEL_ENV) or "").strip()
    ):
        os.environ[NETWORK_MODEL_ENV] = hint.strip()
        applied["tts_model_hint"] = True

    feat = (state.get("features") or {}).get("llm") or {}
    backend = None
    feat_mode = str(feat.get("mode") or "").lower().strip()
    overall_mode = str(state.get("mode") or "").lower().strip()
    b = (
        str(feat.get("backend") or state.get("llm_backend") or "")
        .lower()
        .strip()
    )
    if overall_mode == "local" or feat_mode == "local":
        if not b or b == ONBOARD_LLM_BACKEND:
            b = "local"
    elif feat_mode != "saas" and b != "local":
        b = None

    if b in ("openai", "gemini", "local"):
        os.environ["CONVERSATION_BACKEND"] = b
        os.environ["BACKEND_PROVIDER"] = "openai" if b == "local" else b
        applied["llm"] = True
        backend = b

    applied["llm_backend"] = backend
    return applied


def is_private() -> bool:
    """True only when switchable features run on-device.

    LAN Whisper / LiteLLM / Breeze counts as network (off-device), even
    though those hosts are on the operator LAN. Cloud HF/OpenAI/Gemini
    is also not private.
    """
    state = load()
    overall = str(state.get("mode") or compute_overall(state.get("features") or {})).lower()
    if overall in ("saas", "mixed", "local"):
        return False
    conv = (os.environ.get("CONVERSATION_BACKEND") or "").strip().lower()
    if conv in ("local", "local_pipeline", "openai", "gemini"):
        return False
    return True


def compute_overall(features: dict[str, Any]) -> str:
    """Overall mode from per-feature rows. STT/detect stay onboard (deviations)."""
    tts_saas = str((features.get("tts") or {}).get("mode") or "") == "saas"
    llm_mode = str((features.get("llm") or {}).get("mode") or "").lower().strip()
    llm_saas = llm_mode in ("saas", "local")
    if llm_mode == "local" and not tts_saas:
        return "local"
    if tts_saas and llm_saas:
        return "saas"
    if tts_saas or llm_saas:
        return "mixed"
    return "onboard"
