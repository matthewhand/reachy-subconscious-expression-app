"""Voice profile resolver with per-wake-word / per-mode overrides (issue #181)."""

from __future__ import annotations

import json
import logging
import os
import threading
from dataclasses import dataclass, field, fields as dc_fields
from pathlib import Path
from typing import Any

from reachy_subconscious_expression_app.core import state_paths
from reachy_subconscious_expression_app.core.processing_scope import (
    current,
    device_llm_model,
    model_destination,
)
from reachy_subconscious_expression_app.core.service_tracker import ServiceTracker
from reachy_subconscious_expression_app.wakewords.mode_map import MODES
from reachy_subconscious_expression_app.wakewords import mode_map

log = logging.getLogger(__name__)

class ScopeRefusal(RuntimeError):
    """Raised when a choice is valid but disallowed by the current scope."""


# ---------- Dataclasses ----------


@dataclass(slots=True)
class ProfileOption:
    """A selectable value for a profile field."""

    id: str
    label: str
    allowed: bool = True
    egress: str = "device"  # "device" | "lan" | "cloud"
    health: str = "unknown"  # "ok" | "down" | "unknown"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "allowed": self.allowed,
            "egress": self.egress,
            "health": self.health,
        }

@dataclass(slots=True)
class VoiceProfile:
    """Saved voice profile (user-authored). Empty string means 'inherit'."""

    pipeline: str = ""
    stt: str = ""
    llm: str = ""
    llm_fallback: str = ""
    tts: str = ""
    diarizer: str = ""
    persona: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "pipeline": self.pipeline,
            "stt": self.stt,
            "llm": self.llm,
            "llm_fallback": self.llm_fallback,
            "tts": self.tts,
            "diarizer": self.diarizer,
            "persona": self.persona,
        }

@dataclass(slots=True)
class ResolvedProfile:
    """Fully resolved profile with sources, egress, health, and missing flags."""

    profile: VoiceProfile
    sources: dict[str, str] = field(default_factory=dict)  # field -> "default"|"env"|"saved"|"missing"
    egress: dict[str, str] = field(default_factory=dict)  # field -> "device"|"lan"|"cloud"
    health: dict[str, str] = field(default_factory=dict)  # field -> "ok"|"down"|"unknown"
    missing: dict[str, str] = field(default_factory=dict)  # field -> stale id
    worst_egress: str = "device"  # worst egress among all fields
    persona_name: str = ""  # current persona name for display

# ---------- Constants ----------

PROFILE_FIELDS = tuple(f.name for f in dc_fields(VoiceProfile))

# ---------- File store ----------

_store_cache: tuple[str, int, int, dict] | None = None
_store_cache_lock = threading.Lock()


def store_file() -> Path:
    """Path to the voice-profiles JSON file (respects env override)."""
    p = os.getenv("REACHY_VOICE_PROFILES_FILE")
    if p:
        return Path(p)
    return state_paths.state_dir() / "voice-profiles.json"


def _load_store() -> dict[str, dict[str, dict[str, str]]]:
    """Load and validate the store, cached by mtime+size signature."""
    global _store_cache
    p = store_file()
    try:
        st = p.stat()
        sig = (str(p), st.st_mtime_ns, st.st_size, {})
    except OSError:
        _store_cache = None
        return {}

    if _store_cache is not None and _store_cache[:3] == sig[:3]:
        return _store_cache[3]

    try:
        raw = json.loads(p.read_text(encoding="utf-8") or "{}")
    except Exception:  # noqa: BLE001
        log.warning("voice profiles unreadable; ignoring", exc_info=True)
        raw = {}

    out: dict[str, dict[str, dict[str, str]]] = _validate_store(raw)
    _store_cache = (sig[0], sig[1], sig[2], out)
    return out


def _validate_store(
    raw: dict[str, Any],
) -> dict[str, dict[str, dict[str, str]]]:
    """Coerce raw JSON to level->id->fields dict, dropping unknown levels/fields."""
    out: dict[str, dict[str, dict[str, str]]] = {}
    for level in ("default", "mode", "wake"):
        level_map = raw.get(level)
        if isinstance(level_map, dict):
            out[level] = {}
            for ident, fields in level_map.items():
                if isinstance(fields, dict):
                    clean = {k: str(v) for k, v in fields.items() if k in PROFILE_FIELDS}
                    if clean:
                        out[level][str(ident)] = clean
    return out


def _write_store(data: dict[str, dict[str, dict[str, str]]]) -> None:
    """Atomic write (tmp + replace) so readers never see a torn file."""
    global _store_cache
    p = store_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + f".tmp.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, sort_keys=True)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, p)
    # Invalidate store cache so next read picks up the new version
    with _store_cache_lock:
        _store_cache = None
    clear_options_cache()


def _get_stored(level: str, ident: str) -> VoiceProfile:
    store = _load_store()
    fields_dict = store.get(level, {}).get(ident, {})
    return VoiceProfile(**fields_dict)


def saved_wake_pipeline(wake_id: str | None) -> str:
    """Explicit saved wake pipeline only; never inherit default/env values."""
    if not wake_id:
        return ""
    try:
        value = _get_stored("wake", str(wake_id)).pipeline
    except Exception:  # noqa: BLE001
        log.debug("saved wake pipeline unreadable", exc_info=True)
        return ""
    return value if value in ("local", "pipecat", "diarize") else ""


# ---------- Options cache ----------

_options_cache: tuple[str, dict[str, list[ProfileOption]]] | None = None
_options_cache_lock = threading.Lock()


def clear_options_cache() -> None:
    """Invalidate the get_options() cache (e.g., after save/delete)."""
    global _options_cache
    with _options_cache_lock:
        _options_cache = None


def _scope_signature() -> str:
    """A signature that changes when the effective processing scope changes."""
    return "|".join(
        [
            str(current()),
            os.getenv("REACHY_PIPECAT_ALLOW_CLOUD", "0"),
            os.getenv("REACHY_LLM_MODEL", ""),
            os.getenv("REACHY_STT_BACKEND", ""),
            os.getenv("REACHY_TTS_BACKEND", ""),
        ]
    )


# ---------- Service discovery ----------
def _get_lan_models() -> dict[str, list[str]]:
    """Query ServiceTracker for LAN model lists (STT, LLM, TTS, diarizer)."""
    st = ServiceTracker()
    services = st.get_all()

    stt = [s.id for s in services if s.category == "stt" and s.status == "successful"]  # noqa: SLF001
    llm = [s.id for s in services if s.category == "llm" and s.status == "successful"]  # noqa: SLF001
    tts = [s.id for s in services if s.category == "tts" and s.status == "successful"]  # noqa: SLF001
    diarizer = [s.id for s in services if s.category == "diarizer" and s.status == "successful"]  # noqa: SLF001
    return {"stt": stt, "llm": llm, "tts": tts, "diarizer": diarizer}


# ---------- Option builders ----------

def _pipeline_options(scope: str) -> list[ProfileOption]:
    opts: list[ProfileOption] = []
    # local is always available on device
    opts.append(ProfileOption("local", "Local (on-device)", True, "device", "ok"))
    # pipecat depends on scope
    if scope == "device":
        # pipecat may be LAN or cloud depending on config
        allow_cloud = os.getenv("REACHY_PIPECAT_ALLOW_CLOUD", "0") == "1"
        if allow_cloud:
            opts.append(ProfileOption("pipecat", "Pipecat (cloud)", True, "cloud", "ok"))
        else:
            opts.append(ProfileOption("pipecat", "Pipecat (lan only)", False, "lan", "down"))
    else:
        opts.append(ProfileOption("pipecat", "Pipecat", True, "lan", "ok"))
    # diarize pipeline is always available
    opts.append(ProfileOption("diarize", "Diarize pipeline", True, "device", "ok"))
    return opts


def _stt_options(scope: str) -> list[ProfileOption]:
    opts: list[ProfileOption] = []
    # On-board models
    opts.append(ProfileOption("onboard_tiny", "On-board Tiny", True, "device", "ok"))
    opts.append(ProfileOption("onboard_base", "On-board Base", True, "device", "ok"))
    opts.append(ProfileOption("onboard_small", "On-board Small", True, "device", "ok"))
    # LAN proxy
    if scope != "device":
        lan_models = _get_lan_models()
        for m in lan_models["stt"]:
            opts.append(ProfileOption(f"lan:{m}", f"LAN STT · {m}", True, "lan", "ok"))
    return opts


def _llm_options(scope: str) -> list[ProfileOption]:
    opts: list[ProfileOption] = []
    # Device LLM
    dev = device_llm_model()
    if dev:
        opts.append(ProfileOption(dev, f"Device LLM · {dev}", True, "device", "ok"))
    # LAN models
    if scope != "device":
        lan_models = _get_lan_models()
        for m in lan_models["llm"]:
            opts.append(ProfileOption(f"lan:{m}", f"LAN LLM · {m}", True, "lan", "ok"))
    return opts


def _tts_options(scope: str) -> list[ProfileOption]:
    opts: list[ProfileOption] = []
    # Local piper voices
    opts.append(ProfileOption("piper", "Piper (local)", True, "device", "ok"))
    # LAN proxy
    if scope != "device":
        lan_models = _get_lan_models()
        for m in lan_models["tts"]:
            opts.append(ProfileOption(f"lan:{m}", f"LAN TTS · {m}", True, "lan", "ok"))
    return opts


def _diarizer_options(scope: str) -> list[ProfileOption]:
    opts: list[ProfileOption] = []
    # Local
    opts.append(ProfileOption("moss", "Moss (local)", True, "device", "ok"))
    opts.append(ProfileOption("pyannote", "Pyannote (local)", True, "device", "ok"))
    # LAN
    if scope != "device":
        lan_models = _get_lan_models()
        for m in lan_models["diarizer"]:
            opts.append(ProfileOption(f"lan:{m}", f"LAN Diarizer · {m}", True, "lan", "ok"))
    return opts


def _persona_options() -> list[ProfileOption]:
    from reachy_subconscious_expression_app.identity.personas import featured_personas

    opts: list[ProfileOption] = []
    for p in featured_personas():
        opts.append(ProfileOption(p.id, p.name, True, "device", "ok"))
    return opts


# ---------- Public API ----------


def get_options() -> dict[str, list[ProfileOption]]:
    """Return all selectable options per field, filtered by current processing scope."""
    global _options_cache
    scope = current()
    sig = _scope_signature()

    with _options_cache_lock:
        cached = _options_cache
    if cached is not None and cached[0] == sig:
        return cached[1]

    opts = {
        "pipeline": _pipeline_options(scope),
        "stt": _stt_options(scope),
        "llm": _llm_options(scope),
        "llm_fallback": _llm_options(scope),  # same pool
        "tts": _tts_options(scope),
        "diarizer": _diarizer_options(scope),
        "persona": _persona_options(),
    }

    with _options_cache_lock:
        _options_cache = (sig, opts)
    return opts


def resolve_profile(
    *,
    wake_id: str = "",
    mode: str = "",
) -> ResolvedProfile:
    """Resolve the effective profile for a wake word + mode combination.

    Precedence (highest first): wake-word profile → mode profile → default profile → env defaults.
    """
    # 1) Wake-word saved profile
    wake_profile = _get_stored("wake", wake_id) if wake_id else VoiceProfile()
    # 2) Mode saved profile
    mode_profile = _get_stored("mode", mode) if mode else VoiceProfile()
    # 3) Default saved profile
    default_profile = _get_stored("default", "")
    # 4) Env defaults
    env_profile = VoiceProfile(
        pipeline=os.getenv("REACHY_PIPELINE", "local"),
        stt=os.getenv("REACHY_STT_BACKEND", "onboard_tiny"),
        llm=os.getenv("REACHY_LLM_MODEL", ""),
        llm_fallback=os.getenv("REACHY_LLM_FALLBACK", ""),
        tts=os.getenv("REACHY_TTS_BACKEND", "piper"),
        diarizer=os.getenv("REACHY_DIARIZER", "moss"),
        persona="",
    )

    # Build resolved profile
    merged = VoiceProfile()
    sources: dict[str, str] = {}
    missing: dict[str, str] = {}

    options = get_options()
    opt_ids = {field: {o.id for o in options.get(field, [])} for field in PROFILE_FIELDS}

    for field in PROFILE_FIELDS:
        # Precedence order
        val = ""
        src = "default"
        for profile, label in [
            (wake_profile, "saved"),
            (mode_profile, "saved"),
            (default_profile, "saved"),
            (env_profile, "env"),
        ]:
            candidate = getattr(profile, field)
            if candidate:
                val = candidate
                src = label
                break

        # Validate against current options
        if val and val not in opt_ids.get(field, set()):
            missing[field] = val
            val = ""
            src = "missing"

        setattr(merged, field, val)
        sources[field] = src

    # Fallback persona from current identity
    if not merged.persona:
        from reachy_subconscious_expression_app.identity.personas import current_persona

        p = current_persona()
        merged.persona = p.id if p and hasattr(p, "id") else "default"

    # Egress classification
    egress = {}
    for field in PROFILE_FIELDS:
        value = getattr(merged, field)
        if not value:
            egress[field] = "device"
            continue
        # Find the option to get egress
        opt = next((o for o in options.get(field, []) if o.id == value), None)
        if opt:
            egress[field] = opt.egress
        else:
            # Fallback to model_destination
            dest = model_destination(value)
            egress[field] = dest if dest in ("device", "lan", "cloud") else "device"

    # Health from options
    health = {}
    for field in PROFILE_FIELDS:
        value = getattr(merged, field)
        if not value:
            health[field] = "ok"
            continue
        opt = next((o for o in options.get(field, []) if o.id == value), None)
        health[field] = opt.health if opt else "unknown"

    # Compute worst_egress
    egress_order = {"device": 0, "lan": 1, "cloud": 2}
    worst = "device"
    for v in egress.values():
        if egress_order.get(v, 0) > egress_order.get(worst, 0):
            worst = v

    # Persona name for display
    from reachy_subconscious_expression_app.identity.personas import persona_by_name

    p = persona_by_name(merged.persona)
    persona_display = p.name if p and hasattr(p, "name") else merged.persona

    return ResolvedProfile(
        profile=merged,
        sources=sources,
        egress=egress,
        health=health,
        missing=missing,
        worst_egress=worst,
        persona_name=persona_display,
    )


def validate_profile(profile: VoiceProfile) -> None:
    """Reject unknown IDs and any choice disallowed by the active scope."""
    options = get_options()
    scope = current()
    for name in PROFILE_FIELDS:
        value = getattr(profile, name)
        if not value:
            continue
        choices = {option.id for option in options.get(name, [])}
        if value not in choices:
            raise ValueError(f"Unknown {name}: {value}")
        # Check scope allow
        opt = next((o for o in options.get(name, []) if o.id == value), None)
        if opt and not opt.allowed:
            raise ScopeRefusal(f"{name}={value} disallowed under {scope} scope")


def save_profile(level: str, ident: str, profile: VoiceProfile) -> VoiceProfile:
    """Validate and persist a profile. Returns the saved profile."""
    validate_profile(profile)
    store = _load_store()
    if level not in store:
        store[level] = {}
    # Only save non-empty fields
    fields_dict = {f.name: getattr(profile, f.name) for f in dc_fields(profile) if getattr(profile, f.name)}
    store[level][ident] = fields_dict
    _write_store(store)
    return profile


def delete_profile(level: str, ident: str, field: str | None = None) -> bool:
    """Delete a profile or a single field from it. Returns True if something was removed."""
    store = _load_store()
    if level not in store or ident not in store[level]:
        return False
    if field:
        if field in store[level][ident]:
            del store[level][ident][field]
            if not store[level][ident]:
                del store[level][ident]
            _write_store(store)
            return True
        return False
    else:
        del store[level][ident]
        _write_store(store)
        return True


def all_profiles() -> dict[str, ResolvedProfile]:
    """Return resolved profiles for default, every mode, and every wake word."""
    store = _load_store()
    out: dict[str, ResolvedProfile] = {}
    # Default
    out["default"] = resolve_profile()
    # Modes
    for ident in store.get("mode", {}):
        out[f"mode:{ident}"] = resolve_profile(mode=ident)
    # Wake words
    for ident in store.get("wake", {}):
        out[f"wake:{ident}"] = resolve_profile(wake_id=ident)
    return out