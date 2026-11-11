"""Sample a primitive's evaluate() trajectory for avatar-only Preview.

The WebUI 3D widget cannot run SDK Move objects. Preview therefore returns a
short list of {t, pos, quat, antennas, body_yaw} frames sampled from the same
evaluate() the robot uses. Best-effort: unknown/unloadable names yield [].
"""

from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger("preview_frames")

_DT_S = 0.04
_MAX_S = 8.0
_MAX_FRAMES = 200


def _as_4x4(head: Any):
    import numpy as np
    arr = np.asarray(head, dtype=float)
    if arr.shape == (4, 4):
        return arr
    return None


def _mat_to_quat_xyzw(rm: Any) -> list[float]:
    """Rotation matrix → xyzw quaternion. Shepperd's method, no scipy."""
    m00, m01, m02 = float(rm[0, 0]), float(rm[0, 1]), float(rm[0, 2])
    m10, m11, m12 = float(rm[1, 0]), float(rm[1, 1]), float(rm[1, 2])
    m20, m21, m22 = float(rm[2, 0]), float(rm[2, 1]), float(rm[2, 2])
    trace = m00 + m11 + m22
    if trace > 0.0:
        s = (trace + 1.0) ** 0.5 * 2.0
        w = 0.25 * s
        x = (m21 - m12) / s
        y = (m02 - m20) / s
        z = (m10 - m01) / s
    elif m00 > m11 and m00 > m22:
        s = (1.0 + m00 - m11 - m22) ** 0.5 * 2.0
        w = (m21 - m12) / s
        x = 0.25 * s
        y = (m01 + m10) / s
        z = (m02 + m20) / s
    elif m11 > m22:
        s = (1.0 + m11 - m00 - m22) ** 0.5 * 2.0
        w = (m02 - m20) / s
        x = (m01 + m10) / s
        y = 0.25 * s
        z = (m12 + m21) / s
    else:
        s = (1.0 + m22 - m00 - m11) ** 0.5 * 2.0
        w = (m10 - m01) / s
        x = (m02 + m20) / s
        y = (m12 + m21) / s
        z = 0.25 * s
    return [x, y, z, w]


def _pos_quat(head: Any) -> tuple[list[float], list[float]] | None:
    mat = _as_4x4(head)
    if mat is None:
        return None
    try:
        quat = _mat_to_quat_xyzw(mat[:3, :3])
    except Exception:
        return None
    pos = mat[:3, 3]
    return (
        [float(pos[0]), float(pos[1]), float(pos[2])],
        [float(quat[0]), float(quat[1]), float(quat[2]), float(quat[3])],
    )


def _load_move(name: str, kind: str):
    try:
        from .hf_hub_compat import ensure_local_entry_not_found
        ensure_local_entry_not_found()
    except Exception:
        pass
    if kind == "dance":
        from reachy_mini_dances_library.dance_move import DanceMove
        return DanceMove(name)
    from ..subconscious.motion_executor import build_move
    return build_move(name, kind)  # type: ignore[arg-type]


def _antennas(raw: Any) -> list[float]:
    if raw is None:
        return [0.0, 0.0]
    try:
        seq = list(raw)
    except TypeError:
        return [0.0, 0.0]
    if len(seq) < 2:
        return [0.0, 0.0]
    return [float(seq[0]), float(seq[1])]


def sample_preview_frames(name: str, kind: str | None) -> tuple[list[dict], float]:
    """Return (frames, duration_s). Empty frames if the move cannot be sampled."""
    if not name or kind not in ("dance", "emotion"):
        return [], 0.0
    try:
        move = _load_move(name, kind)
    except Exception:
        log.debug("preview sample: cannot load %s/%s", kind, name, exc_info=True)
        return [], 0.0
    try:
        duration = float(getattr(move, "duration", 0.0) or 0.0)
    except Exception:
        duration = 0.0
    if duration <= 0:
        duration = 2.0
    duration = min(duration, _MAX_S)
    frames: list[dict] = []
    t = 0.0
    while t <= duration + 1e-9 and len(frames) < _MAX_FRAMES:
        eval_t = min(t, max(0.0, duration - 1e-4))
        try:
            head, antennas, body_yaw = move.evaluate(eval_t)
        except Exception:
            if frames:
                break
            log.debug("preview sample: evaluate failed %s/%s t=%s", kind, name, eval_t, exc_info=True)
            return [], 0.0
        pq = _pos_quat(head)
        if pq is None:
            t += _DT_S
            continue
        pos, quat = pq
        by = 0.0
        try:
            by = float(body_yaw or 0.0)
        except Exception:
            by = 0.0
        frames.append({
            "t": round(float(t), 4),
            "pos": pos,
            "quat": quat,
            "antennas": _antennas(antennas),
            "body_yaw": by,
        })
        t += _DT_S
    dur = frames[-1]["t"] if frames else 0.0
    return frames, dur
