"""Motors-off Statue peek pose + a no-image occlusion check (issue #89).

Why this pose
-------------
Reachy Mini's head is a Stewart platform sitting in a 3D-printed torso bowl
(the shroud). In the bundled URDF (``webui/static/robot-3d/reachy-mini.urdf``):

* ``body_down_3dprint`` / ``body_top_3dprint`` visuals sit at z ≈ 0.195 m in
  the torso frame — the white bowl around the neck.
* Stewart actuators mount on that torso near z ≈ 0.042 m.
* The camera and ``camera_optical`` frames are fixed on the head plate
  (``xl_330``) only a few centimetres above it
  (xyz ≈ -0.032, -0.050, 0.003 m).

Sleep docks the head into that bowl (chin down). After torque-off, gravity
sags the unpowered Stewart by roughly 8–15° pitch-down, so a level rest
leaves the lower FOV filled with the near, relatively uniform shroud —
which blinds the cheap Statue motion pass and the #87 two-stage wave gate.

The peek pose is a short torque-on ease to a **side-tilted, chin-raised**
setpoint so that *after* torque release and sag the camera still looks over
the rim ("sneaky peek"):

* **yaw +32°** (app: + = left) — look past the tallest part of the circular
  rim toward a side opening.
* **pitch −18°** — ``create_head_pose`` positive pitch nods toward the
  carpet (live-measured in ``guard/look_at.py``); negative raises the chin.
  Command extra look-up so ~10° of gravity sag still clears the shroud.
* **roll +16°** (same sign as yaw) — lean the camera over that rim.
* **ease 0.4 s** (≥ 0.3 s) then **hold 0.15 s**, then disable. Torque-on
  window is only that ease+hold.

On-robot tuning: env ``REACHY_STATUE_PEEK_*`` or user-settings
``statue_peek_*`` (user setting wins). Never persist camera images; the
view check is metrics-only (uniform bottom band ⇒ likely shroud).
"""
from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("statue_peek")

# create_head_pose degrees. Pitch is SDK/live-measured (negative = look up).
DEFAULT_YAW_DEG = 32.0
DEFAULT_PITCH_DEG = -18.0
DEFAULT_ROLL_DEG = 16.0
DEFAULT_EASE_S = 0.4
DEFAULT_HOLD_S = 0.15

YAW_LO, YAW_HI = -40.0, 40.0
PITCH_LO, PITCH_HI = -40.0, 40.0
ROLL_LO, ROLL_HI = -40.0, 40.0
EASE_LO, EASE_HI = 0.3, 2.0
HOLD_LO, HOLD_HI = 0.05, 1.0

ENV_VIEW_FILE = "REACHY_STATUE_PEEK_VIEW_FILE"
_DEFAULT_VIEW_FILE = "/tmp/reachy-statue-peek-view.json"

# Occlusion heuristic: a large near-uniform band at the bottom of the frame
# is the shroud sitting in the near field.
_BOTTOM_FRAC = 0.35
_UNIFORM_DELTA = 12.0
_OCCLUDED_UNIFORMITY = 0.55
_OCCLUDED_STD = 18.0

# Tests (and callers) may patch this to skip the real wait.
sleep = time.sleep


@dataclass(frozen=True)
class PeekPose:
    yaw_deg: float
    pitch_deg: float
    roll_deg: float
    ease_s: float
    hold_s: float


def coerce_peek_pose(*, yaw_deg: float, pitch_deg: float, roll_deg: float,
                     ease_s: float, hold_s: float) -> PeekPose:
    def _clip(v: float, lo: float, hi: float) -> float:
        return max(lo, min(hi, float(v)))

    return PeekPose(
        yaw_deg=_clip(yaw_deg, YAW_LO, YAW_HI),
        pitch_deg=_clip(pitch_deg, PITCH_LO, PITCH_HI),
        roll_deg=_clip(roll_deg, ROLL_LO, ROLL_HI),
        ease_s=_clip(ease_s, EASE_LO, EASE_HI),
        hold_s=_clip(hold_s, HOLD_LO, HOLD_HI),
    )


def _float_env(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _setting(key: str, default: float) -> float:
    try:
        from ..core import user_settings
        v = user_settings.get(key)
        if v is not None:
            return float(v)
    except Exception:
        pass
    return default


def peek_pose() -> PeekPose:
    """User setting (if set) wins, then env, then the URDF-reasoned defaults."""
    yaw = _setting("statue_peek_yaw_deg",
                   _float_env("REACHY_STATUE_PEEK_YAW_DEG", DEFAULT_YAW_DEG))
    pitch = _setting("statue_peek_pitch_deg",
                     _float_env("REACHY_STATUE_PEEK_PITCH_DEG", DEFAULT_PITCH_DEG))
    roll = _setting("statue_peek_roll_deg",
                    _float_env("REACHY_STATUE_PEEK_ROLL_DEG", DEFAULT_ROLL_DEG))
    ease = _setting("statue_peek_ease_s",
                    _float_env("REACHY_STATUE_PEEK_EASE_S", DEFAULT_EASE_S))
    hold = _setting("statue_peek_hold_s",
                    _float_env("REACHY_STATUE_PEEK_HOLD_S", DEFAULT_HOLD_S))
    return coerce_peek_pose(yaw_deg=yaw, pitch_deg=pitch, roll_deg=roll,
                            ease_s=ease, hold_s=hold)


def pose_view(pose: PeekPose | None = None) -> dict[str, float]:
    return asdict(pose or peek_pose())


def _head_pose(pose: PeekPose):
    try:
        from reachy_mini.utils import create_head_pose
        return create_head_pose(
            pitch=pose.pitch_deg, yaw=pose.yaw_deg, roll=pose.roll_deg,
            degrees=True)
    except Exception:
        return {"pitch": pose.pitch_deg, "yaw": pose.yaw_deg,
                "roll": pose.roll_deg, "degrees": True}


def apply_peek(reachy, *, blocked_fn: Callable[[], bool] | None = None) -> bool:
    """Briefly torque on, ease to the peek pose, hold, torque off.

    Returns False if ``blocked_fn`` is true before or during the move (sleep
    lock / e-stop). Soft command failures still disable torque and return
    True so Statue rest can continue. Never raises.
    """
    blocked = blocked_fn or (lambda: False)
    if reachy is None or blocked():
        return False
    pose = peek_pose()
    try:
        reachy.enable_motors()
    except Exception:
        log.debug("statue peek: enable_motors failed", exc_info=True)
        return not blocked()
    try:
        if blocked():
            return False
        head = _head_pose(pose)
        t0 = time.monotonic()
        try:
            reachy.goto_target(head=head, duration=pose.ease_s)
        except TypeError:
            try:
                reachy.goto_target(head, duration=pose.ease_s)
            except Exception:
                log.debug("statue peek: goto_target failed", exc_info=True)
        except Exception:
            log.debug("statue peek: goto_target failed", exc_info=True)
        remain = max(0.0, pose.ease_s - (time.monotonic() - t0))
        if remain:
            sleep(remain)
        if pose.hold_s:
            sleep(pose.hold_s)
        return not blocked()
    finally:
        try:
            reachy.disable_motors()
        except Exception:
            log.debug("statue peek: disable_motors failed", exc_info=True)


def _as_array(frame: Any):
    try:
        import numpy as np
    except Exception:
        return None
    if frame is None:
        return None
    try:
        arr = np.asarray(frame)
    except Exception:
        return None
    if arr.ndim not in (2, 3) or arr.size < 16:
        return None
    if arr.dtype != np.uint8:
        try:
            arr = arr.astype("uint8")
        except Exception:
            return None
    return arr


def analyze_peek_view(frame: Any) -> dict[str, Any]:
    """Metrics-only: is the bottom of the frame a large near-uniform region?

    That pattern is the torso shroud in the near field after a slumped rest.
    Never includes image bytes.
    """
    arr = _as_array(frame)
    if arr is None:
        return {"occluded": None, "bottom_uniformity": None,
                "error": "no_frame"}
    try:
        import numpy as np
        if arr.ndim == 3:
            gray = arr.mean(axis=2)
        else:
            gray = arr.astype("float64")
        h = int(gray.shape[0])
        cut = max(1, int(h * (1.0 - _BOTTOM_FRAC)))
        bottom = gray[cut:, :]
        if bottom.size == 0:
            return {"occluded": None, "bottom_uniformity": None,
                    "error": "empty"}
        med = float(np.median(bottom))
        near = np.abs(bottom - med) <= _UNIFORM_DELTA
        uniformity = float(near.mean())
        std = float(bottom.std())
        occluded = bool(uniformity >= _OCCLUDED_UNIFORMITY and std <= _OCCLUDED_STD)
        return {
            "occluded": occluded,
            "bottom_uniformity": round(uniformity, 4),
            "bottom_std": round(std, 3),
            "bottom_frac": _BOTTOM_FRAC,
        }
    except Exception:
        log.debug("statue peek view analysis failed", exc_info=True)
        return {"occluded": None, "bottom_uniformity": None,
                "error": "analyze_failed"}


def view_file() -> Path:
    raw = (os.environ.get(ENV_VIEW_FILE) or "").strip()
    return Path(raw) if raw else Path(_DEFAULT_VIEW_FILE)


def _metrics_only(report: dict[str, Any]) -> dict[str, Any]:
    banned = ("jpeg", "image", "png", "pixels", "base64", "frame_bytes")
    out: dict[str, Any] = {}
    for k, v in report.items():
        lk = str(k).lower()
        if any(b in lk for b in banned):
            continue
        if isinstance(v, (bytes, bytearray, memoryview)):
            continue
        out[k] = v
    return out


def write_peek_view(report: dict[str, Any], *, path: Path | None = None) -> bool:
    """Persist metrics only (never image bytes). Best-effort, no raise."""
    p = path or view_file()
    payload = _metrics_only(dict(report))
    payload.setdefault("ts", time.time())
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + f".tmp.{os.getpid()}")
        tmp.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        os.replace(tmp, p)
        return True
    except Exception:
        log.debug("statue peek view write failed", exc_info=True)
        return False


def read_peek_view(path: Path | None = None) -> dict[str, Any] | None:
    p = path or view_file()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(raw, dict):
        return None
    return _metrics_only(raw)


def analyze_published_jpeg(jpeg_bytes: bytes | None) -> dict[str, Any] | None:
    """Best-effort decode of an already-published JPEG. Never writes."""
    if not jpeg_bytes:
        return None
    arr = None
    try:
        import cv2
        import numpy as np
        buf = np.frombuffer(jpeg_bytes, dtype=np.uint8)
        arr = cv2.imdecode(buf, cv2.IMREAD_COLOR)
    except Exception:
        arr = None
    if arr is None:
        try:
            import io
            from PIL import Image
            import numpy as np
            img = Image.open(io.BytesIO(jpeg_bytes))
            arr = np.asarray(img)
        except Exception:
            return None
    return analyze_peek_view(arr)
