"""User settings the robot owner can change by voice (issue #65).

One small JSON file in the XDG state dir (``user-settings.json``; override with
``REACHY_USER_SETTINGS_FILE``). It is NOT ``.env``, it is never committed, and
it holds only the allow-listed keys below — every value is validated and
clamped on write AND on read, so a hand-edited or corrupt file can never push
an out-of-range number into the guardian.

Allow-list (the complete voice-reachable surface — no credentials, no URLs.
``processing_scope`` is a policy enum, not a host or key):

==========================  ========  ================  ====================================
key                         type      range / values    consumer
==========================  ========  ================  ====================================
``statue_rest_s``           float     5 .. 3600         seconds idle in Statue before the
                                                        motors rest (torque off)
``idle_sleep_s``            float     60 .. 86400       idle seconds before auto-Sleep
``noise_wake_return_s``     float     15 .. 600         idle seconds after a noise wake
                                                        before silent return-to-sleep
``no_person_aggressive_s``  float     15 .. 1800        seconds with nobody in view
                                                        before the aggressive sleep timer
``noise_wake_enabled``      bool      true / false      sustained noise: Sleep -> Statue
``noise_wake_sensitivity``  str       low|normal|high   noise-wake ratio over ambient
``volume_pct``              int       5 .. 100          speaker level restored on wake
``wave_idle_interval_s``    float     0.5 .. 5          seconds between idle wave pose
                                                        checks in Statue (issue #82)
``wave_diff_thresh``        float     0.005 .. 0.25     Statue stage-1 changed-pixel
                                                        fraction (issue #84)
``wave_settle_s``           float     0 .. 15           seconds after torque-off /
                                                        mode change before stage 1
                                                        hard re-seeds (issue #93)
``wave_reseed_s``           float     2 .. 60           seconds of stage-1 motion
                                                        with no person before a
                                                        stuck-background re-seed
``pose_imgsz``              int       128 .. 640        yolov8n-pose inference size (px)
``torch_threads``           int       1 .. 4            torch intra-op thread cap
``statue_peek_yaw_deg``     float     -40 .. 40         motors-off Statue peek yaw (°)
``statue_peek_pitch_deg``   float     -40 .. 40         peek pitch (create_head_pose °;
                                                        negative looks up over the shroud)
``statue_peek_roll_deg``    float     -40 .. 40         peek roll (°)
``statue_peek_ease_s``      float     0.3 .. 2          peek ease duration (s)
``statue_peek_hold_s``      float     0.05 .. 1         peek hold before torque-off (s)
``track_fine_band_deg``     float     2 .. 30           chat-track head-only band (°)
``track_torso_share``       float     0.3 .. 1          fraction of large yaw to torso
``track_torso_speed_deg``   float     2 .. 30           max body-yaw step per tick (°)
``track_head_recenter_deg`` float     1 .. 25           head re-centre rate (° / tick)
``wake_words``              csv       model ids         armed wake-word list (issue #111)
``processing_scope``        enum      device|lan|cloud  where speech/chat may run
``think_cue_device``        enum      off|motion|motion+sound  thinking cue on-device
``think_cue_lan``           enum      off|motion|motion+sound  thinking cue on LAN
``think_cue_cloud``         enum      off|motion|motion+sound  thinking cue on cloud
``voice_mode``              enum      local|auto|pipecat_fast|diarize|haru  which voice path runs
==========================  ========  ================  ====================================

Wake-word listening on/off is owned by ``behaviours.listening`` (``off:voice``)
and sleep lock by ``behaviours.sleep_lock``; the voice tools drive those
directly. Reads are cheap (mtime-cached) so consumers read live.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .state_paths import persistent_path

log = logging.getLogger("user_settings")

ENV_FILE = "REACHY_USER_SETTINGS_FILE"


@dataclass(frozen=True)
class Spec:
    kind: str                       # float | int | bool | enum | csv
    lo: float | None = None
    hi: float | None = None
    choices: tuple[str, ...] = ()
    doc: str = ""


ALLOWED: dict[str, Spec] = {
    "statue_rest_s": Spec("float", 5, 3600,
                          doc="idle seconds in Statue before the motors rest"),
    "idle_sleep_s": Spec("float", 60, 86400,
                         doc="idle seconds before Reachy goes to Sleep"),
    "noise_wake_return_s": Spec("float", 15, 600,
                                doc="idle seconds after a noise wake before "
                                    "silent return-to-sleep"),
    "no_person_aggressive_s": Spec("float", 15, 1800,
                                   doc="seconds with nobody in view before "
                                       "the aggressive return-to-sleep timer"),
    "noise_wake_enabled": Spec("bool",
                               doc="sustained noise moves Sleep to Statue"),
    "noise_wake_sensitivity": Spec("enum", choices=("low", "normal", "high"),
                                   doc="how far above ambient counts as noise"),
    "volume_pct": Spec("int", 5, 100,
                       doc="speaker volume restored when Reachy wakes"),
    "wave_idle_interval_s": Spec("float", 0.5, 5.0,
                                 doc="idle seconds between Statue wave pose checks"),
    "wave_diff_thresh": Spec("float", 0.005, 0.25,
                             doc="Statue stage-1 changed-pixel fraction"),
    "wave_settle_s": Spec("float", 0.0, 15.0,
                          doc="seconds after torque-off/mode change before "
                              "stage-1 hard re-seeds the background"),
    "wave_reseed_s": Spec("float", 2.0, 60.0,
                          doc="seconds of stage-1 motion with no person "
                              "before a stuck-background re-seed"),
    "pose_imgsz": Spec("int", 128, 640,
                       doc="yolov8n-pose inference size in pixels"),
    "torch_threads": Spec("int", 1, 4,
                          doc="torch intra-op threads for vision models"),
    "statue_peek_yaw_deg": Spec("float", -40, 40,
                                doc="motors-off Statue peek head yaw (degrees)"),
    "statue_peek_pitch_deg": Spec("float", -40, 40,
                                  doc="motors-off Statue peek pitch (degrees; "
                                      "create_head_pose, negative = look up)"),
    "statue_peek_roll_deg": Spec("float", -40, 40,
                                 doc="motors-off Statue peek head roll (degrees)"),
    "statue_peek_ease_s": Spec("float", 0.3, 2.0,
                               doc="seconds to ease the Statue peek pose"),
    "statue_peek_hold_s": Spec("float", 0.05, 1.0,
                               doc="seconds to hold the Statue peek before torque-off"),
    "track_fine_band_deg": Spec("float", 2.0, 30.0,
                                doc="chat-track head-only fine-adjust band (degrees)"),
    "track_torso_share": Spec("float", 0.3, 1.0,
                              doc="fraction of a large yaw error given to the torso"),
    "track_torso_speed_deg": Spec("float", 2.0, 30.0,
                                  doc="max body-yaw step per tracking tick (degrees)"),
    "track_head_recenter_deg": Spec("float", 1.0, 25.0,
                                    doc="head re-centre rate while the torso "
                                        "takes over the offset (degrees/tick)"),
    "wake_words": Spec("csv",
                       doc="comma-separated wake-word model ids (okay_nabu, …)"),
    "processing_scope": Spec("enum", choices=("device", "lan", "cloud"),
                             doc="where Reachy may run speech and chat "
                                 "(device = this robot only, lan = robot plus "
                                 "home-LAN LiteLLM proxy, cloud = remote mix)"),
    "think_cue_device": Spec("enum", choices=("off", "motion", "motion+sound"),
                             doc="thinking cue while processing on-device"),
    "think_cue_lan": Spec("enum", choices=("off", "motion", "motion+sound"),
                             doc="thinking cue while processing on the LAN"),
    "think_cue_cloud": Spec("enum", choices=("off", "motion", "motion+sound"),
                             doc="thinking cue while processing in the cloud"),
    "voice_mode": Spec("enum", choices=("local", "auto", "pipecat_fast", "diarize", "haru"),
                       doc="voice path after a wake word: usual local, "
                           "Pipecat fast path, speaker-aware diarize, or "
                           "Haru speech-to-speech"),
}

_lock = threading.Lock()
_cache: dict[str, Any] = {"key": None, "data": {}}
# Bumped on every in-process write so per-frame gates that re-use a
# setting-derived answer (core.throttled_check) see the change at once.
_generation = 0


def generation() -> int:
    return _generation


class SettingError(ValueError):
    """Unknown key or un-parseable value (the message is safe to speak)."""


def settings_file() -> Path:
    return persistent_path(ENV_FILE, "user-settings.json")


def coerce(key: str, value: Any) -> Any:
    """Validate + clamp ``value`` for ``key``; raise SettingError otherwise."""
    spec = ALLOWED.get(key)
    if spec is None:
        raise SettingError(f"I can't change '{key}' by voice.")
    if spec.kind == "bool":
        if isinstance(value, bool):
            return value
        v = str(value).strip().lower()
        if v in ("1", "true", "yes", "on", "enable", "enabled"):
            return True
        if v in ("0", "false", "no", "off", "disable", "disabled"):
            return False
        raise SettingError(f"'{value}' is not on or off.")
    if spec.kind == "enum":
        v = str(value).strip().lower()
        if v not in spec.choices:
            raise SettingError("Choose one of: " + ", ".join(spec.choices) + ".")
        return v
    if spec.kind == "csv":
        if isinstance(value, (list, tuple)):
            raw_parts = [str(x) for x in value]
        else:
            raw_parts = str(value).split(",")
        cleaned: list[str] = []
        for part in raw_parts:
            name = part.strip()
            if not name:
                continue
            if not re.fullmatch(r"[A-Za-z0-9_]+", name):
                raise SettingError(f"'{name}' is not a wake-word name.")
            if name not in cleaned:
                cleaned.append(name)
        if not cleaned:
            raise SettingError("Tell me at least one wake word.")
        return ",".join(cleaned)
    try:
        num = float(value)
    except (TypeError, ValueError):
        raise SettingError(f"'{value}' is not a number.") from None
    if num != num or num in (float("inf"), float("-inf")):
        raise SettingError(f"'{value}' is not a usable number.")
    num = max(spec.lo, min(spec.hi, num))
    return int(round(num)) if spec.kind == "int" else float(num)


def _read_all() -> dict[str, Any]:
    p = settings_file()
    try:
        st = p.stat()
    except FileNotFoundError:
        return {}
    except OSError:
        return {}
    sig = (str(p), st.st_mtime_ns, st.st_size)
    with _lock:
        if _cache["key"] == sig:
            return dict(_cache["data"])
    try:
        raw = json.loads(p.read_text(encoding="utf-8") or "{}")
    except Exception:  # noqa: BLE001 — corrupt file == no overrides
        log.warning("user settings unreadable; ignoring", exc_info=True)
        raw = {}
    data: dict[str, Any] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            try:
                data[k] = coerce(k, v)
            except SettingError:
                continue            # unknown / invalid keys are dropped
    with _lock:
        _cache["key"], _cache["data"] = sig, dict(data)
    return data


def all_settings() -> dict[str, Any]:
    """Every explicitly set (valid) key."""
    return _read_all()


def get(key: str, default: Any = None) -> Any:
    if key not in ALLOWED:
        return default
    return _read_all().get(key, default)


def set_value(key: str, value: Any) -> Any:
    """Validate, clamp and persist (atomic). Returns the stored value."""
    v = coerce(key, value)
    p = settings_file()
    data = _read_all()
    data[key] = v
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + f".tmp.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(data, sort_keys=True, indent=1))
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, p)
    global _generation
    with _lock:
        _cache["key"] = None
        _generation += 1
    log.info("user setting %s = %r", key, v)
    return v


def clear(key: str) -> bool:
    """Drop one override (back to the env / built-in default)."""
    if key not in ALLOWED:
        return False
    data = _read_all()
    if key not in data:
        return False
    del data[key]
    p = settings_file()
    tmp = p.with_name(p.name + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, sort_keys=True, indent=1), encoding="utf-8")
    os.replace(tmp, p)
    global _generation
    with _lock:
        _cache["key"] = None
        _generation += 1
    return True
