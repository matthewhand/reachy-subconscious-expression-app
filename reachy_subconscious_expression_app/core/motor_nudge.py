"""Operator motor-nudge catalog.

Reachy Mini is commanded as BASE yaw + HEAD pose (Stewart IK) + two
antennas — not raw Stewart-leg angles (those bind the neck).
"""

from __future__ import annotations

import json
import logging
import math
import os
from pathlib import Path

log = logging.getLogger("motor_nudge")

POSE_FILE = Path(os.environ.get("REACHY_NUDGE_POSE_FILE", "/tmp/reachy-nudge-pose.json"))

# Degrees, operator-facing. +body_yaw / +head_yaw = left (app convention).
JOINTS: dict[str, dict] = {
    "body_yaw": {"label": "Base yaw", "min": -60.0, "max": 60.0},
    "head_yaw": {"label": "Head yaw", "min": -40.0, "max": 40.0},
    "head_pitch": {"label": "Head pitch", "min": -25.0, "max": 25.0},
    "head_roll": {"label": "Head roll", "min": -20.0, "max": 20.0},
    "antenna_left": {"label": "Antenna L", "min": -80.0, "max": 80.0},
    "antenna_right": {"label": "Antenna R", "min": -80.0, "max": 80.0},
}

MAX_ABS_DELTA_DEG = 30.0


def parse_arg(arg: str | None) -> tuple[str, float] | None:
    """Parse ``joint:+5.0`` (relative degrees). None if invalid."""
    raw = (arg or "").strip()
    if not raw or ":" not in raw:
        return None
    joint, _, rest = raw.partition(":")
    joint = joint.strip().lower()
    if joint not in JOINTS:
        return None
    try:
        delta = float(rest.strip())
    except (TypeError, ValueError):
        return None
    if abs(delta) > MAX_ABS_DELTA_DEG or abs(delta) < 1e-6:
        return None
    return joint, delta


def clamp(joint: str, deg: float) -> float:
    spec = JOINTS[joint]
    return max(spec["min"], min(spec["max"], float(deg)))


def zero_pose() -> dict[str, float]:
    return {name: 0.0 for name in JOINTS}


def read_pose(path: Path | None = None) -> dict[str, float]:
    p = path or POSE_FILE
    pose = zero_pose()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return pose
    if not isinstance(data, dict):
        return pose
    for name in JOINTS:
        try:
            pose[name] = clamp(name, float(data.get(name, 0.0)))
        except (TypeError, ValueError):
            pass
    return pose


def write_pose(pose: dict[str, float], path: Path | None = None) -> bool:
    p = path or POSE_FILE
    body = {name: clamp(name, float(pose.get(name, 0.0))) for name in JOINTS}
    tmp = p.with_suffix(p.suffix + ".tmp")
    try:
        tmp.write_text(json.dumps(body), encoding="utf-8")
        tmp.replace(p)
        return True
    except OSError:
        log.debug("write_pose failed for %s", p, exc_info=True)
        return False


def snapshot_pose(path: Path | None = None) -> dict[str, float]:
    """Where the robot is now, in operator degrees.

    Prefers live ``/ws/joints`` so a relative +15° is +15 from the body, not
    from a stale pose file. Falls back to the pose file when joints are
    unpublished (tests, watchdog down).
    """
    pose = read_pose(path)
    try:
        from ..subconscious.motor_state import read_joint_positions
        jp = read_joint_positions()
    except Exception:
        return pose
    if not jp:
        return pose
    live = operator_angles_from_joints(jp)
    return {name: clamp(name, float(live.get(name, pose[name]))) for name in JOINTS}


def _base_pose(path: Path | None, base: dict[str, float] | None) -> dict[str, float]:
    if base is None:
        return read_pose(path)
    out = zero_pose()
    for name in JOINTS:
        try:
            out[name] = clamp(name, float(base.get(name, 0.0)))
        except (TypeError, ValueError):
            pass
    return out


def apply_delta(
    joint: str,
    delta_deg: float,
    path: Path | None = None,
    *,
    base: dict[str, float] | None = None,
) -> dict[str, float]:
    pose = _base_pose(path, base)
    pose[joint] = clamp(joint, float(pose.get(joint, 0.0)) + float(delta_deg))
    write_pose(pose, path)
    note_last_joint(joint)
    return pose


def apply_absolute(
    joint: str,
    deg: float,
    path: Path | None = None,
    *,
    base: dict[str, float] | None = None,
) -> dict[str, float]:
    """Set one axis to an operator-facing degree value (clamped to catalog)."""
    pose = _base_pose(path, base)
    pose[joint] = clamp(joint, float(deg))
    write_pose(pose, path)
    note_last_joint(joint)
    return pose


def antennas_to_sdk(pose: dict[str, float]) -> list[float]:
    """SDK ``goto_target(antennas=)`` is ``[right, left]`` radians.

    Operator +deg = raise. The pair is mirror-mounted, so raise-right is
    negative on the right motor and raise-left is positive on the left.
    """
    return [
        -math.radians(float(pose.get("antenna_right", 0.0))),
        math.radians(float(pose.get("antenna_left", 0.0))),
    ]


def _euler_deg_from_quat(quat: object) -> dict[str, float] | None:
    """Decompose a [x, y, z, w] quaternion to intrinsic roll/pitch/yaw degrees."""
    try:
        x, y, z, w = (float(quat[0]), float(quat[1]), float(quat[2]), float(quat[3]))  # type: ignore[index]
    except (IndexError, TypeError, ValueError):
        return None
    n = math.sqrt(x * x + y * y + z * z + w * w)
    if n == 0:
        return None
    x, y, z, w = x / n, y / n, z / n, w / n
    roll = math.atan2(2.0 * (w * x + y * z), 1.0 - 2.0 * (x * x + y * y))
    pitch = math.asin(max(-1.0, min(1.0, 2.0 * (w * y - z * x))))
    yaw = math.atan2(2.0 * (w * z + x * y), 1.0 - 2.0 * (y * y + z * z))
    return {
        "roll": math.degrees(roll),
        "pitch": math.degrees(pitch),
        "yaw": math.degrees(yaw),
    }


def _wrap_deg(deg: float) -> float:
    x = (float(deg) + 180.0) % 360.0 - 180.0
    return 180.0 if x == -180.0 else x


def world_look_yaw_deg(pose: dict[str, float]) -> float:
    """World/foot look yaw: torso yaw plus neck-relative head yaw.

    ``create_head_pose(yaw=)`` is T_world_head. Operator ``head_yaw`` is
    relative to the torso so Base yaw turns the whole robot, not just the neck.
    """
    return float(pose.get("body_yaw") or 0.0) + float(pose.get("head_yaw") or 0.0)


def operator_angles_from_joints(jp: dict | None) -> dict[str, float]:
    """Map live ``/ws/joints`` payload to operator-facing degrees.

    Body yaw is ``head[0]`` (radians). Antennas are SDK ``[right, left]``:
    operator left = +deg(SDK[1]), operator right = −deg(SDK[0]). Head euler
    comes from ``head_pose.quat`` (same xyz as ``create_head_pose``).

    ``head_yaw`` is **relative to the torso** (world look minus body yaw).
    The UI Base-yaw slider must not steal look into the Stewart neck.
    """
    out = zero_pose()
    if not isinstance(jp, dict):
        return out
    head = jp.get("head")
    if isinstance(head, (list, tuple)) and head:
        try:
            out["body_yaw"] = round(math.degrees(float(head[0])), 2)
        except (TypeError, ValueError):
            pass
    ants = jp.get("antennas")
    if isinstance(ants, (list, tuple)) and len(ants) >= 2:
        try:
            out["antenna_right"] = round(-math.degrees(float(ants[0])), 2)
            out["antenna_left"] = round(math.degrees(float(ants[1])), 2)
        except (TypeError, ValueError):
            pass
    hp = jp.get("head_pose")
    quat = hp.get("quat") if isinstance(hp, dict) else None
    eul = _euler_deg_from_quat(quat)
    if eul:
        out["head_roll"] = round(eul["roll"], 2)
        out["head_pitch"] = round(eul["pitch"], 2)
        out["head_yaw"] = round(_wrap_deg(eul["yaw"] - out["body_yaw"]), 2)
    return out


ANTENNA_JOINTS = frozenset({"antenna_left", "antenna_right"})
LAST_JOINT_FILE = Path(os.environ.get(
    "REACHY_NUDGE_LAST_JOINT_FILE", "/tmp/reachy-nudge-last-joint.txt"))


def is_antenna_joint(joint: str | None) -> bool:
    return (joint or "").strip().lower() in ANTENNA_JOINTS


def note_last_joint(joint: str | None) -> None:
    """Remember which axis the most recent puppet nudge edited."""
    j = (joint or "").strip().lower()
    if j not in JOINTS:
        return
    try:
        tmp = LAST_JOINT_FILE.with_suffix(LAST_JOINT_FILE.suffix + ".tmp")
        tmp.write_text(j, encoding="utf-8")
        tmp.replace(LAST_JOINT_FILE)
    except OSError:
        log.debug("note_last_joint failed", exc_info=True)


def read_last_joint() -> str | None:
    try:
        j = LAST_JOINT_FILE.read_text(encoding="utf-8").strip().lower()
    except OSError:
        return None
    return j if j in JOINTS else None


def antennas_only_goto_kwargs(pose: dict[str, float], *, duration: float = 0.35) -> dict:
    """goto_target kwargs that move antennas only (no head / body_yaw).

    ``body_yaw=None`` is explicit: the SDK default is 0.0, which re-centred
    the torso on every antenna nudge (issue #54).
    """
    return {"antennas": antennas_to_sdk(pose), "duration": float(duration),
            "body_yaw": None}
