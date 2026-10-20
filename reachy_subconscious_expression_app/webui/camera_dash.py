"""Read-only camera-dashboard snapshot (issue #100).

Composes existing status / debug facts for the /workspace Camera pane.
Never returns image bytes, secrets, LAN addresses, or home paths.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from ..behaviours.wave_motion import DEFAULT_DIFF_THRESH
from ..core import live_contracts, user_settings
from ..guardian import statue_peek

MODE_SLEEP = "sleep"
MODE_SLEEP_LOCKED = "sleep_locked"
MODE_STATUE_REST = "statue_rest"
MODE_STATUE = "statue"
MODE_CHAT = "chat"
MODE_GUARD = "guard"
MODE_ESTOP = "estop"
MODE_UNKNOWN = "unknown"

MODE_LABELS = {
    MODE_SLEEP: "Sleep",
    MODE_SLEEP_LOCKED: "Sleep · lock",
    MODE_STATUE_REST: "Rest",
    MODE_STATUE: "Statue",
    MODE_CHAT: "Chat",
    MODE_GUARD: "Guard",
    MODE_ESTOP: "E-stop",
    MODE_UNKNOWN: "—",
}

WAVE_STATS_ENV = "REACHY_WAVE_STATS_FILE"
WAVE_SETTLE_ENV = "REACHY_WAVE_SETTLE_S"
WAVE_RESEED_ENV = "REACHY_WAVE_RESEED_S"
WAVE_SETTLE_DEFAULT = 2.5
WAVE_RESEED_DEFAULT = 8.0

TRACK_KNOBS = (
    # key, env, default, lo, hi — same clamps as chat_tracking.resolve_knob
    ("track_fine_band_deg", "REACHY_TRACK_FINE_BAND_DEG", 20.0, 2.0, 30.0),
    ("track_torso_share", "REACHY_TRACK_TORSO_SHARE", 1.0, 0.3, 1.0),
    ("track_torso_speed_deg", "REACHY_TRACK_TORSO_SPEED_DEG", 12.0, 2.0, 30.0),
    ("track_head_recenter_deg", "REACHY_TRACK_HEAD_RECENTER_DEG", 8.0, 1.0, 25.0),
)

_CHAT_STATES = frozenset({"LISTENING", "THINKING", "SPEAKING"})
_WAVE_COUNTERS = (
    "stage1_ticks", "stage1_motion", "pose_runs", "diff_skips",
)
_WAVE_DIFFS = ("stage1_diff_mean", "stage1_diff_max", "stage1_thresh")


def _num(v: Any, nd: int = 3) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return round(float(v), nd)


def _int(v: Any) -> int | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return int(v)


def _float_env(name: str) -> float | None:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def mode_of(guardian: dict | None, subconscious: dict | None) -> dict[str, Any]:
    """Short mode + torque for the Camera pane."""
    g = guardian if isinstance(guardian, dict) else {}
    sub = subconscious if isinstance(subconscious, dict) else {}
    locked = g.get("sleep_locked") is True
    estop = g.get("motor_estop") is True
    rest = sub.get("motors_at_rest")
    if estop:
        key = MODE_ESTOP
        torque = "estop"
    elif g.get("guard_mode_engaged") is True:
        key = MODE_GUARD
        torque = "off" if rest is True else ("on" if rest is False else None)
    else:
        state = str(g.get("state") or "").upper()
        if state == "SLEEPING":
            key = MODE_SLEEP_LOCKED if locked else MODE_SLEEP
        elif state in _CHAT_STATES:
            key = MODE_CHAT
        elif state == "IDLE":
            key = MODE_STATUE_REST if rest is True else MODE_STATUE
        else:
            key = MODE_UNKNOWN
        if rest is True:
            torque = "off"
        elif rest is False:
            torque = "on"
        else:
            torque = None
    return {
        "key": key,
        "label": MODE_LABELS[key],
        "torque": torque,
        "sleep_locked": locked,
        "rest_ok": not locked and not estop,
        "motion_parked": key in (MODE_SLEEP, MODE_SLEEP_LOCKED),
    }


def peek_metrics() -> dict[str, Any]:
    """Numbers-only peek view; never image bytes."""
    pose = statue_peek.pose_view()
    last = statue_peek.read_peek_view() or {}
    published = live_contracts.read_camera_frame()
    live = statue_peek.analyze_published_jpeg(published) if published else None
    report = live or last or {}
    return {
        "yaw_deg": _num(pose.get("yaw_deg"), 1),
        "pitch_deg": _num(pose.get("pitch_deg"), 1),
        "roll_deg": _num(pose.get("roll_deg"), 1),
        "occluded": report.get("occluded") if isinstance(report, dict) else None,
        "bottom_uniformity": _num(
            report.get("bottom_uniformity") if isinstance(report, dict) else None
        ),
    }


def _read_json_file(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8") or "{}")
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def wave_stats_file() -> Path:
    """XDG / env path the guardian publishes stage-1 counters to (#103)."""
    from ..core.state_paths import persistent_path
    return persistent_path(WAVE_STATS_ENV, "wave-stats.json")


def _live_wave_stats() -> dict[str, Any] | None:
    """In-process guardian stage-1 snapshot, if this process hosts one."""
    try:
        from ..guardian.orchestrator import live_guardian
        g = live_guardian()
        if g is None:
            return None
        snap = g.wave_dash_snapshot()
        return snap if isinstance(snap, dict) else None
    except Exception:
        return None


def _wave_snapshot(guardian: dict | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    out.update(_read_json_file(wave_stats_file()))
    if isinstance(guardian, dict):
        wave = guardian.get("wave")
        if isinstance(wave, dict):
            out.update(wave)
        for k in _WAVE_COUNTERS + _WAVE_DIFFS + ("settle", "reseed", "settling"):
            if k in guardian and k not in out:
                out[k] = guardian[k]
    live = _live_wave_stats()
    if isinstance(live, dict):
        out.update(live)
    return out


def _wave_knob(key: str, env: str, default: float) -> float:
    if key in user_settings.ALLOWED:
        v = user_settings.get(key)
        if v is not None:
            return float(v)
    env_v = _float_env(env)
    if env_v is not None:
        return env_v
    return float(default)


def wave_metrics(guardian: dict | None, *, parked: bool) -> dict[str, Any]:
    snap = _wave_snapshot(guardian)
    ticks = _int(snap.get("stage1_ticks"))
    motion = _int(snap.get("stage1_motion"))
    pose_runs = _int(snap.get("pose_runs"))
    skips = _int(snap.get("diff_skips"))
    skip_pct = None
    if pose_runs is not None and skips is not None:
        total = pose_runs + skips
        skip_pct = round(100.0 * skips / total, 1) if total else 0.0
    settle = snap.get("settle")
    if settle is None:
        settle = snap.get("settling")
    reseed = snap.get("reseed")
    available = any(v is not None for v in (ticks, motion, pose_runs, skips))
    return {
        "stage1_ticks": ticks,
        "stage1_motion": motion,
        "pose_runs": pose_runs,
        "diff_skips": skips,
        "skip_pct": skip_pct,
        "available": available,
        "stage1_diff_mean": _num(snap.get("stage1_diff_mean")),
        "stage1_diff_max": _num(snap.get("stage1_diff_max")),
        "stage1_thresh": _num(snap.get("stage1_thresh")),
        "settle": settle if isinstance(settle, (bool, str)) else None,
        "reseed": reseed if isinstance(reseed, (bool, str)) else None,
        "parked": bool(parked),
        "knobs": {
            "wave_diff_thresh": _wave_knob(
                "wave_diff_thresh", "REACHY_WAVE_DIFF_THRESH",
                DEFAULT_DIFF_THRESH),
            "wave_settle_s": _wave_knob(
                "wave_settle_s", WAVE_SETTLE_ENV, WAVE_SETTLE_DEFAULT),
            "wave_reseed_s": _wave_knob(
                "wave_reseed_s", WAVE_RESEED_ENV, WAVE_RESEED_DEFAULT),
        },
    }


def tracking_knobs() -> dict[str, float]:
    """Torso-first knobs: setting > REACHY_TRACK_* env > built-in default (#97/#103)."""
    from ..behaviours.chat_tracking import resolve_knob
    return {
        key: resolve_knob(key, env, default, lo, hi)
        for key, env, default, lo, hi in TRACK_KNOBS
    }


def slack_images() -> dict[str, Any]:
    """Whether Guard detections post images to Slack. No secrets or IDs."""
    configured = False
    enabled = False
    post = False
    try:
        from ..integrations import slack
        configured = bool(slack.INSTANCE.is_configured())
        enabled = bool(slack.INSTANCE.is_enabled())
        post = bool(slack.config().get("post_detections"))
    except Exception:
        pass
    return {
        "images": "on" if post else "off",
        "post_detections": post,
        "configured": configured,
        "enabled": enabled,
        "pending": True,
    }


def build_camera_dash(
    guardian: dict | None = None,
    subconscious: dict | None = None,
) -> dict[str, Any]:
    mode = mode_of(guardian, subconscious)
    return {
        "mode": mode,
        "peek": peek_metrics(),
        "wave": wave_metrics(guardian, parked=mode["motion_parked"]),
        "tracking": tracking_knobs(),
        "slack": slack_images(),
    }
