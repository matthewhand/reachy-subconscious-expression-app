"""Activity diary — a rolling log of every expression/dance the robot plays,
in ANY mode, tagged with the robot's HEAD END-STATE after the move settled.

Motivation (operator request): in guard mode some expressions/dances leave the
head tilted or facing downward. There was no way to tell which primitives are
"safe" (end roughly level) versus which leave the head pointing at the floor.
This diary records, per played primitive, the post-move head pose — flagging
both a nose-down pitch ("facing down") and a sideways roll ("tilted") — so the
operator can curate a safe-list from real data instead of guesswork.

Two execution paths feed this log (they are SEPARATE code paths — see the
motor-control map): the subconscious motion executor (normal/chat/notification
desires) and the guard patrol's ``_play_guard_emotion`` (intruder alerts). Both
call :func:`log_activity` right after the move settles.

Storage: one JSON object per line, appended to an XDG-state jsonl (survives a
reboot, unlike the ephemeral ``/tmp`` motor files). Bounded retention so the
file can't grow without limit. All writes are best-effort and NEVER raise into
the motor path — a diary hiccup must not wedge an expression or a patrol.
"""

from __future__ import annotations

import json
import logging
import math
import os
import time
from pathlib import Path
from typing import Any

from ..core.state_paths import persistent_path

log = logging.getLogger(__name__)

# Persistent path (env-overridable, same precedence as the other state files).
DIARY_FILE_ENV = "REACHY_ACTIVITY_DIARY_FILE"
DIARY_BASENAME = "activity-diary.jsonl"

# Retention: keep the newest ~N entries. We trim lazily once the file grows
# past TRIM_TRIGGER so the common append path stays a cheap O(1) write.
MAX_ENTRIES = 2000
TRIM_TRIGGER = 3000

# Heuristic threshold (degrees) past which we flag the head as "facing down".
# Operator-tunable: the raw pitch is always recorded, so the flag is just a
# convenience and can be recomputed/retuned from the stored data.
FACING_DOWN_DEG = float(os.environ.get("REACHY_DIARY_FACING_DOWN_DEG", "12"))

# Heuristic threshold (degrees) past which we flag the head as "tilted" — a
# sideways ROLL away from level. Roll, not total tilt: a head merely turned to
# the side (yaw, e.g. guard panning) is still a neutral stance. Same deal as
# above: the raw roll is always recorded, so the flag is retunable after the fact.
TILTED_DEG = float(os.environ.get("REACHY_DIARY_TILTED_DEG", "15"))


def diary_path() -> Path:
    return persistent_path(DIARY_FILE_ENV, DIARY_BASENAME)


def _euler_deg_from_quat(quat: list[float]) -> dict[str, float] | None:
    """Decompose a [x, y, z, w] quaternion to intrinsic roll/pitch/yaw degrees.

    ``pitch`` is the nose up/down component we care about for "facing down";
    ``tilt`` is the total angle (deg) away from the neutral/identity pose
    (``2*acos(|w|)``), a convention-free "how far off level" magnitude.
    """
    try:
        x, y, z, w = (float(quat[0]), float(quat[1]), float(quat[2]), float(quat[3]))
    except (IndexError, TypeError, ValueError):
        return None
    # Normalise defensively (the daemon's quats are unit, but be safe).
    n = math.sqrt(x * x + y * y + z * z + w * w)
    if n == 0:
        return None
    x, y, z, w = x / n, y / n, z / n, w / n
    roll = math.atan2(2.0 * (w * x + y * z), 1.0 - 2.0 * (x * x + y * y))
    pitch = math.asin(max(-1.0, min(1.0, 2.0 * (w * y - z * x))))
    yaw = math.atan2(2.0 * (w * z + x * y), 1.0 - 2.0 * (y * y + z * z))
    tilt = 2.0 * math.acos(min(1.0, abs(w)))
    return {
        "roll_deg": round(math.degrees(roll), 2),
        "pitch_deg": round(math.degrees(pitch), 2),
        "yaw_deg": round(math.degrees(yaw), 2),
        "tilt_deg": round(math.degrees(tilt), 2),
    }


def _read_head_end_state() -> dict[str, Any] | None:
    """Best-effort snapshot of the head's settled pose from the watchdog file
    (``/tmp/reachy-joint-positions.json``, refreshed every ~500 ms). Returns a
    compact dict with the decomposed euler angles + the raw pose, or None."""
    try:
        from ..subconscious.motor_state import read_joint_positions
        jp = read_joint_positions()
    except Exception:
        return None
    if not isinstance(jp, dict):
        return None
    out: dict[str, Any] = {}
    hp = jp.get("head_pose")
    if isinstance(hp, dict) and isinstance(hp.get("quat"), list):
        euler = _euler_deg_from_quat(hp["quat"])
        if euler:
            out.update(euler)
        out["pos"] = hp.get("pos")
        out["quat"] = hp.get("quat")
    if isinstance(jp.get("head"), list):
        out["head_joints"] = jp["head"]
    if isinstance(jp.get("antennas"), list):
        out["antennas"] = jp["antennas"]
    return out or None


def log_activity(
    *,
    primitive: str | None,
    kind: str | None,
    mode: str,
    source: str | None = None,
    intent: str | None = None,
    intensity: float | None = None,
    duration_s: float | None = None,
    primitives: list[str] | None = None,
    sound_played: bool | None = None,
) -> None:
    """Append one diary entry for a played primitive plus the head end-state,
    flagging ``facing_down`` (nose-down pitch) and ``tilted`` (sideways roll)
    when the pose is known.

    ``sound_played`` is True when the primary move's sidecar SFX was enabled
    for that play (``play_move(..., sound=True)`` with a known policy), False
    when muted / no sidecar, or None for legacy entries that predate the field.

    Best-effort: any failure is swallowed (logged at debug) so the caller — a
    motor-execution path — is never disturbed. ``mode`` is "subconscious" or
    "guard"; ``primitive`` is the primary primitive name played.
    """
    try:
        head = _read_head_end_state()
        entry: dict[str, Any] = {
            "ts": round(time.time(), 3),
            "primitive": primitive,
            "kind": kind,
            "mode": mode,
            "source": source,
            "intent": intent,
            "intensity": intensity,
            "duration_s": duration_s,
            "head": head,
        }
        if sound_played is not None:
            entry["sound_played"] = bool(sound_played)
        if primitives and len(primitives) > 1:
            entry["primitives"] = primitives
        if head and "pitch_deg" in head:
            entry["facing_down"] = bool(head["pitch_deg"] < -FACING_DOWN_DEG)
        if head and "roll_deg" in head:
            entry["tilted"] = bool(abs(head["roll_deg"]) > TILTED_DEG)
        p = diary_path()
        with p.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        _maybe_trim(p)
    except Exception:
        log.debug("activity_diary.log_activity failed (non-fatal)", exc_info=True)


def _maybe_trim(p: Path) -> None:
    """Keep the file bounded: once it exceeds TRIM_TRIGGER lines, rewrite it
    with only the newest MAX_ENTRIES. Cheap amortised cost (runs rarely)."""
    try:
        with p.open("r", encoding="utf-8") as fh:
            lines = fh.readlines()
        if len(lines) <= TRIM_TRIGGER:
            return
        tail = lines[-MAX_ENTRIES:]
        tmp = p.with_suffix(p.suffix + ".tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            fh.writelines(tail)
            fh.flush()
            os.fsync(fh.fileno())
        tmp.replace(p)
        log.info("activity_diary: trimmed %s to %d entries", p, len(tail))
    except Exception:
        log.debug("activity_diary trim failed (non-fatal)", exc_info=True)


def read_activities(offset: int = 0, limit: int = 100) -> dict[str, Any]:
    """Read diary entries newest-first, paginated. Returns
    ``{count, offset, limit, entries:[...]}``. Missing file → empty."""
    offset = max(0, offset)
    limit = max(1, min(limit, 500))
    p = diary_path()
    entries: list[dict[str, Any]] = []
    try:
        if p.exists():
            with p.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entries.append(json.loads(line))
                    except (ValueError, json.JSONDecodeError):
                        continue
    except OSError:
        log.debug("read_activities failed (non-fatal)", exc_info=True)
    entries.reverse()  # newest first
    total = len(entries)
    page = entries[offset:offset + limit]
    return {"count": total, "offset": offset, "limit": limit, "entries": page}


def summarize(min_samples: int = 1) -> list[dict[str, Any]]:
    """Aggregate per-primitive curation stats over the whole diary — the
    operator's "which expressions leave the head down or tilted?" view.

    One row per (primitive, kind): play count, mean/worst pitch, mean/worst
    roll, how often it ended facing-down or tilted (``off_neutral_rate``: the
    fraction of entries flagged facing-down OR tilted — an entry that is both
    counts once), sidecar audio play rate (``sound_play_rate`` among plays
    that recorded ``sound_played``), and a derived verdict. Sorted worst-first
    (most likely to leave the head off neutral). Legacy entries without roll
    or sound fields are handled conservatively.
    """
    all_entries = read_activities(offset=0, limit=500)["entries"]
    # read_activities caps at 500; pull the full set for the summary instead.
    p = diary_path()
    rows: dict[tuple[str, str], dict[str, Any]] = {}
    try:
        raw: list[dict[str, Any]] = []
        if p.exists():
            with p.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        raw.append(json.loads(line))
                    except (ValueError, json.JSONDecodeError):
                        continue
        else:
            raw = all_entries
    except OSError:
        raw = all_entries

    for e in raw:
        name = e.get("primitive") or "?"
        kind = e.get("kind") or "?"
        head = e.get("head") or {}
        pitch = head.get("pitch_deg")
        roll = head.get("roll_deg")
        key = (name, kind)
        r = rows.setdefault(key, {
            "primitive": name, "kind": kind, "count": 0,
            "_pitches": [], "_rolls": [], "facing_down_count": 0,
            "tilted_count": 0, "off_neutral_count": 0,
            "sound_played_count": 0, "sound_known_count": 0,
            "last_ts": None,
        })
        r["count"] += 1
        if isinstance(pitch, (int, float)):
            r["_pitches"].append(float(pitch))
        if isinstance(roll, (int, float)):
            r["_rolls"].append(float(roll))
        if e.get("facing_down"):
            r["facing_down_count"] += 1
        if e.get("tilted"):  # missing key (legacy entry) == not tilted
            r["tilted_count"] += 1
        if e.get("facing_down") or e.get("tilted"):
            r["off_neutral_count"] += 1  # per-entry OR — no double count
        if "sound_played" in e:
            r["sound_known_count"] += 1
            if e.get("sound_played"):
                r["sound_played_count"] += 1
        ts = e.get("ts")
        if isinstance(ts, (int, float)):
            r["last_ts"] = ts if r["last_ts"] is None else max(r["last_ts"], ts)

    out: list[dict[str, Any]] = []
    for r in rows.values():
        if r["count"] < min_samples:
            continue
        pitches = r.pop("_pitches")
        rolls = r.pop("_rolls")
        mean_pitch = round(sum(pitches) / len(pitches), 2) if pitches else None
        worst_pitch = round(min(pitches), 2) if pitches else None  # most nose-down
        mean_roll = round(sum(rolls) / len(rolls), 2) if rolls else None
        # Most-tilted roll either way: largest magnitude, sign kept.
        worst_roll = round(max(rolls, key=abs), 2) if rolls else None
        down_rate = round(r["facing_down_count"] / r["count"], 2) if r["count"] else 0.0
        tilted_rate = round(r["tilted_count"] / r["count"], 2) if r["count"] else 0.0
        off_rate = round(r["off_neutral_count"] / r["count"], 2) if r["count"] else 0.0
        sk = r["sound_known_count"]
        if sk:
            sound_rate = round(r["sound_played_count"] / sk, 2)
        else:
            sound_rate = None
        if off_rate >= 0.5:
            verdict = "avoid"
        elif off_rate > 0.0:
            verdict = "sometimes"
        elif mean_pitch is not None or mean_roll is not None:
            verdict = "safe"
        else:
            verdict = "unknown"
        r["mean_pitch_deg"] = mean_pitch
        r["worst_pitch_deg"] = worst_pitch
        r["mean_roll_deg"] = mean_roll
        r["worst_roll_deg"] = worst_roll
        r["facing_down_rate"] = down_rate
        r["tilted_rate"] = tilted_rate
        r["off_neutral_rate"] = off_rate
        r["sound_play_rate"] = sound_rate
        r["verdict"] = verdict
        out.append(r)
    # Worst-first: highest off-neutral rate, then most nose-down worst pitch.
    out.sort(key=lambda r: (-r["off_neutral_rate"],
                            (r["worst_pitch_deg"] if r["worst_pitch_deg"] is not None else 0)))
    return out
