"""Guard-mode operator settings — patrol motion, expression, gallery.

Persistent, dashboard-tunable knobs over how the guard patrol behaves (distinct
from the boot-arm flag in :mod:`guard.boot`):

  * ``pan_interval_s`` — the ACTUAL pause between pans (seconds). This is the
    patrol's base inter-move cadence, not an add-on. A very small value means
    near-constant motion, which tends to make the head dip over time — the UI
    warns at <= 1s. Default 60s.
  * ``express_on_detection`` — play an expressive alert emotion when a person /
    animal is identified. Default ON.
  * ``express_emotions`` — which alert emotions are eligible (a subset of
    :data:`ALERT_EMOTION_CHOICES`). Default = all of them.
  * ``express_order`` — ``"random"`` (pick one at random per lock-on) or
    ``"sequential"`` (cycle through the selected list in order). Default random.
  * ``stand_up_straight`` — re-square to a neutral posture each time the sweep
    crosses centre, before any further motion. Default ON.
  * ``neutral_head_up`` / ``neutral_antenna_angle`` — the neutral posture the
    stand-up-straight reset assumes: how far the head tilts up and how high the
    antennas rise (radians). Yaw is always 0 (facing forward). Defaults match
    the patrol's built-in "up" head hint and the antenna "quiet" band height.
  * ``gallery_rotate_unidentified`` — rotate (delete) gallery frames with NO
    computer-vision detection, EXCEPT the most-recent few (so the live strip
    always shows what we just saw and only the older archive is filtered down to
    identified objects). Default ON.
  * ``recent_count`` — how many most-recent frames the Guard-tab "Recent" strip
    shows (M105). Default 5; clamped to ``[RECENT_COUNT_MIN, RECENT_COUNT_MAX]``.
    Purely a WebUI display knob — it does NOT affect retention.
  * ``panorama_mode`` — M109 first-class PANORAMA MODE. When ON the Guard-tab
    Event Gallery shows per-session stitched panoramas instead of the individual
    recent strip; when OFF (default) the recent strip + one-off Panorama button
    show, unchanged. Purely a WebUI display knob — it does NOT affect retention.

All settings persist in one tiny JSON file in the state dir (survives reboot)
and are read fresh when the guardian builds the patrol / the gallery prunes. A
per-key env var still wins for tests/advanced ops.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from ..core.state_paths import persistent_path
from .patrol import DEFAULT_ALERT_EMOTIONS

log = logging.getLogger("guard.settings")

GUARD_SETTINGS_FILE: Path = persistent_path(
    "REACHY_GUARD_SETTINGS_FILE", "guard-settings.json")

# The fixed catalogue of alert emotions an operator can enable (the curated
# ("alert", *) intents — see guard.patrol). The picker offers exactly these.
ALERT_EMOTION_CHOICES: tuple[str, ...] = DEFAULT_ALERT_EMOTIONS

# ---- defaults -------------------------------------------------------------
PAN_INTERVAL_S_DEFAULT: float = 60.0
PAN_ANGLE_DEG_DEFAULT: float = 34.0          # rotation each side (≈0.6 rad)
EXPRESS_ON_DETECTION_DEFAULT: bool = True
EXPRESS_ORDER_DEFAULT: str = "random"        # "random" | "sequential"
STAND_UP_STRAIGHT_DEFAULT: bool = True
# Neutral-posture pose. ``neutral_head_up`` is the head PITCH in DEGREES (0 =
# level, the canonical upright that cures a dipped head; positive tilts up).
# ``neutral_antenna_angle`` is the antenna splay MAGNITUDE in radians, applied
# symmetrically as [-a, +a] — the SDK's own init posture is ±0.1745 (±10°,
# "offset to reduce shaking at vertical"), which is our default.
NEUTRAL_HEAD_UP_DEFAULT: float = 0.0          # head pitch, degrees (0 = level)
NEUTRAL_ANTENNA_ANGLE_DEFAULT: float = 0.1745  # ±10° splay (SDK INIT antennas)
GALLERY_ROTATE_UNIDENTIFIED_DEFAULT: bool = True
# How many most-recent frames the gallery always keeps regardless of the
# rotate-unidentified filter (so the live strip shows raw recency).
GALLERY_RECENT_KEEP: int = 5
# M105 — how many most-recent frames the Guard-tab "Recent" strip displays.
# A pure display knob (does NOT touch retention). Default 5.
RECENT_COUNT_DEFAULT: int = 5
# M109 — panorama mode (per-session stitched panoramas vs. the recent strip).
# A pure WebUI display knob (does NOT touch retention). Default OFF.
PANORAMA_MODE_DEFAULT: bool = False

# Sanity bounds so a fat-fingered value can't wedge the patrol or the servos.
PAN_INTERVAL_MAX_S: float = 3600.0
PAN_ANGLE_DEG_MIN: float = 1.0
PAN_ANGLE_DEG_MAX: float = 90.0   # body yaw can't sensibly exceed 90° each side
NEUTRAL_HEAD_UP_MIN: float = -30.0   # head pitch degrees (down)
NEUTRAL_HEAD_UP_MAX: float = 30.0    # head pitch degrees (up)
NEUTRAL_ANTENNA_ANGLE_MAX: float = 2.0
# M105 — recent-strip display count bounds (sane: at least one, no more than 50).
RECENT_COUNT_MIN: int = 1
RECENT_COUNT_MAX: int = 50
# Informational threshold; the UI shows a head-dip warning at/below this.
PAN_DIP_WARN_AT_S: float = 1.0


def _truthy(raw: str) -> bool:
    return raw.strip().lower() in ("on", "1", "true", "yes")


def _load() -> dict:
    try:
        data = json.loads(GUARD_SETTINGS_FILE.read_text())
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, OSError, ValueError):
        return {}
    except Exception:  # noqa: BLE001
        log.debug("guard settings read failed", exc_info=True)
        return {}


def _clamped_float(raw, default: float, lo: float, hi: float) -> float:
    try:
        val = default if raw is None else float(raw)
    except (TypeError, ValueError):
        val = default
    return max(lo, min(val, hi))


def _clamped_int(raw, default: int, lo: int, hi: int) -> int:
    try:
        val = default if raw is None else int(raw)
    except (TypeError, ValueError):
        val = default
    return max(lo, min(val, hi))


# ---- getters --------------------------------------------------------------


def pan_interval_s() -> float:
    """The actual pause between pans (seconds). Env
    ``REACHY_GUARD_PAN_INTERVAL_S`` wins; else the persisted value; else the
    default. Clamped to ``[0, PAN_INTERVAL_MAX_S]``."""
    raw = os.environ.get("REACHY_GUARD_PAN_INTERVAL_S")
    if raw is None:
        raw = _load().get("pan_interval_s")
    return _clamped_float(raw, PAN_INTERVAL_S_DEFAULT, 0.0, PAN_INTERVAL_MAX_S)


def pan_angle_deg() -> float:
    """How far the patrol rotates each side of centre (degrees). Env
    ``REACHY_GUARD_PAN_ANGLE_DEG`` wins; else persisted; else default. Clamped to
    ``[PAN_ANGLE_DEG_MIN, PAN_ANGLE_DEG_MAX]``."""
    raw = os.environ.get("REACHY_GUARD_PAN_ANGLE_DEG")
    if raw is None:
        raw = _load().get("pan_angle_deg")
    return _clamped_float(raw, PAN_ANGLE_DEG_DEFAULT,
                          PAN_ANGLE_DEG_MIN, PAN_ANGLE_DEG_MAX)


def express_on_detection() -> bool:
    raw = os.environ.get("REACHY_GUARD_EXPRESS_ON_DETECTION")
    if raw is not None:
        return _truthy(raw)
    val = _load().get("express_on_detection")
    return EXPRESS_ON_DETECTION_DEFAULT if val is None else bool(val)


def express_emotions() -> list[str]:
    """The enabled alert emotions (a subset of :data:`ALERT_EMOTION_CHOICES`).

    Falls back to ALL choices when unset/empty/malformed — never returns an
    empty list, so an empty selection can't silently disable the flourish while
    the toggle is still on (the toggle is the off switch)."""
    val = _load().get("express_emotions")
    if isinstance(val, list):
        chosen = [e for e in val if e in ALERT_EMOTION_CHOICES]
        if chosen:
            return chosen
    return list(ALERT_EMOTION_CHOICES)


def express_order() -> str:
    raw = os.environ.get("REACHY_GUARD_EXPRESS_ORDER")
    if raw is None:
        raw = _load().get("express_order")
    return raw if raw in ("random", "sequential") else EXPRESS_ORDER_DEFAULT


def stand_up_straight() -> bool:
    raw = os.environ.get("REACHY_GUARD_STAND_UP_STRAIGHT")
    if raw is not None:
        return _truthy(raw)
    val = _load().get("stand_up_straight")
    return STAND_UP_STRAIGHT_DEFAULT if val is None else bool(val)


def neutral_head_up() -> float:
    """Neutral-posture head pitch in degrees (0 = level; positive tilts up)."""
    return _clamped_float(
        _load().get("neutral_head_up"), NEUTRAL_HEAD_UP_DEFAULT,
        NEUTRAL_HEAD_UP_MIN, NEUTRAL_HEAD_UP_MAX)


def neutral_antenna_angle() -> float:
    return _clamped_float(
        _load().get("neutral_antenna_angle"), NEUTRAL_ANTENNA_ANGLE_DEFAULT,
        0.0, NEUTRAL_ANTENNA_ANGLE_MAX)


def gallery_rotate_unidentified() -> bool:
    raw = os.environ.get("REACHY_GUARD_GALLERY_ROTATE_UNIDENTIFIED")
    if raw is not None:
        return _truthy(raw)
    val = _load().get("gallery_rotate_unidentified")
    return GALLERY_ROTATE_UNIDENTIFIED_DEFAULT if val is None else bool(val)


def recent_count() -> int:
    """M105 — how many most-recent frames the Guard-tab "Recent" strip shows.
    Env ``REACHY_GUARD_RECENT_COUNT`` wins; else persisted; else the default.
    Clamped to ``[RECENT_COUNT_MIN, RECENT_COUNT_MAX]``."""
    raw = os.environ.get("REACHY_GUARD_RECENT_COUNT")
    if raw is None:
        raw = _load().get("recent_count")
    return _clamped_int(raw, RECENT_COUNT_DEFAULT,
                        RECENT_COUNT_MIN, RECENT_COUNT_MAX)


def panorama_mode() -> bool:
    """M109 — whether the Guard-tab Event Gallery shows per-session panoramas
    (ON) or the individual recent strip + one-off Panorama button (OFF, default).
    Env ``REACHY_GUARD_PANORAMA_MODE`` wins; else the persisted value; else the
    default. Purely a WebUI display knob — it does NOT affect retention."""
    raw = os.environ.get("REACHY_GUARD_PANORAMA_MODE")
    if raw is not None:
        return _truthy(raw)
    val = _load().get("panorama_mode")
    return PANORAMA_MODE_DEFAULT if val is None else bool(val)


def settings() -> dict:
    """All current effective settings as a JSON-friendly dict (for the API)."""
    return {
        "pan_interval_s": pan_interval_s(),
        "pan_angle_deg": pan_angle_deg(),
        "express_on_detection": express_on_detection(),
        "express_emotions": express_emotions(),
        "express_order": express_order(),
        "stand_up_straight": stand_up_straight(),
        "neutral_head_up": neutral_head_up(),
        "neutral_antenna_angle": neutral_antenna_angle(),
        "gallery_rotate_unidentified": gallery_rotate_unidentified(),
        "recent_count": recent_count(),
        "panorama_mode": panorama_mode(),
    }


# ---- setter ---------------------------------------------------------------


def _write(data: dict) -> None:
    GUARD_SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = GUARD_SETTINGS_FILE.with_suffix(
        GUARD_SETTINGS_FILE.suffix + f".tmp.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as _f:
        _f.write(json.dumps(data, indent=2))
        _f.flush()
        os.fsync(_f.fileno())
    os.replace(tmp, GUARD_SETTINGS_FILE)


def set_settings(
    *,
    pan_interval_s: float | None = None,
    pan_angle_deg: float | None = None,
    express_on_detection: bool | None = None,
    express_emotions: list | None = None,
    express_order: str | None = None,
    stand_up_straight: bool | None = None,
    neutral_head_up: float | None = None,
    neutral_antenna_angle: float | None = None,
    gallery_rotate_unidentified: bool | None = None,
    recent_count: int | None = None,
    panorama_mode: bool | None = None,
) -> tuple[bool, str]:
    """Persist any subset of the guard settings (atomic merge write).

    Returns ``(ok, error_message)``. Out-of-range / malformed values are
    rejected so the patrol can't be tuned into a wedged state.
    """
    data = _load()
    if pan_interval_s is not None:
        try:
            v = float(pan_interval_s)
        except (TypeError, ValueError):
            return False, "pan_interval_s must be a number"
        if not (0.0 <= v <= PAN_INTERVAL_MAX_S):
            return False, f"pan_interval_s must be 0..{PAN_INTERVAL_MAX_S:.0f}"
        data["pan_interval_s"] = v
    if pan_angle_deg is not None:
        try:
            v = float(pan_angle_deg)
        except (TypeError, ValueError):
            return False, "pan_angle_deg must be a number"
        if not (PAN_ANGLE_DEG_MIN <= v <= PAN_ANGLE_DEG_MAX):
            return False, f"pan_angle_deg must be {PAN_ANGLE_DEG_MIN:.0f}..{PAN_ANGLE_DEG_MAX:.0f}"
        data["pan_angle_deg"] = v
    if express_on_detection is not None:
        data["express_on_detection"] = bool(express_on_detection)
    if express_emotions is not None:
        if not isinstance(express_emotions, list):
            return False, "express_emotions must be a list"
        bad = [e for e in express_emotions if e not in ALERT_EMOTION_CHOICES]
        if bad:
            return False, f"unknown emotion(s): {', '.join(map(str, bad))}"
        data["express_emotions"] = list(express_emotions)
    if express_order is not None:
        if express_order not in ("random", "sequential"):
            return False, "express_order must be 'random' or 'sequential'"
        data["express_order"] = express_order
    if stand_up_straight is not None:
        data["stand_up_straight"] = bool(stand_up_straight)
    if neutral_head_up is not None:
        try:
            v = float(neutral_head_up)
        except (TypeError, ValueError):
            return False, "neutral_head_up must be a number"
        if not (NEUTRAL_HEAD_UP_MIN <= v <= NEUTRAL_HEAD_UP_MAX):
            return False, f"neutral_head_up must be {NEUTRAL_HEAD_UP_MIN}..{NEUTRAL_HEAD_UP_MAX}"
        data["neutral_head_up"] = v
    if neutral_antenna_angle is not None:
        try:
            v = float(neutral_antenna_angle)
        except (TypeError, ValueError):
            return False, "neutral_antenna_angle must be a number"
        if not (0.0 <= v <= NEUTRAL_ANTENNA_ANGLE_MAX):
            return False, f"neutral_antenna_angle must be 0..{NEUTRAL_ANTENNA_ANGLE_MAX}"
        data["neutral_antenna_angle"] = v
    if gallery_rotate_unidentified is not None:
        data["gallery_rotate_unidentified"] = bool(gallery_rotate_unidentified)
    if recent_count is not None:
        try:
            v = int(recent_count)
        except (TypeError, ValueError):
            return False, "recent_count must be an integer"
        if not (RECENT_COUNT_MIN <= v <= RECENT_COUNT_MAX):
            return False, f"recent_count must be {RECENT_COUNT_MIN}..{RECENT_COUNT_MAX}"
        data["recent_count"] = v
    if panorama_mode is not None:
        data["panorama_mode"] = bool(panorama_mode)
    try:
        _write(data)
        log.info("guard settings updated: %s", data)
        return True, ""
    except OSError as e:
        log.warning("guard settings write to %s failed", GUARD_SETTINGS_FILE,
                    exc_info=True)
        return False, str(e)
