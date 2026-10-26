"""Issue #205: the simple Health card (``/health/panel``).

Read-only and on demand: every value is computed only while a browser polls
``/health/panel.json`` (the page polls every 2 s and stops when hidden).
Sources: the guardian state file, the motor state file, the ambient-noise
file, the guardian's in-memory snapshot socket (``core.obs_status``) and a
few ``/proc`` + ``/sys`` reads. No LLM calls, no writes, no hosts or paths.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

PROC = Path("/proc")
THERMAL = Path("/sys/class/thermal/thermal_zone0/temp")
THROTTLE_CACHE_S = 10.0
_throttle_cache: dict[str, Any] = {"at": 0.0, "value": None}
_cpu_prev: dict[str, Any] = {"at": 0.0, "rows": None}
_load_lock = threading.Lock()  # concurrent polls share the caches

_THROTTLE_BITS = {
    0: "under-voltage", 1: "freq capped", 2: "throttled", 3: "soft temp limit",
}


def _read(path: Path) -> str | None:
    try:
        return path.read_text()
    except OSError:
        return None


def _cpu_rows(text: str | None) -> list[tuple[int, int]]:
    rows: list[tuple[int, int]] = []
    for line in (text or "").splitlines():
        if line.startswith("cpu") and line[3:4].isdigit():
            nums = [int(x) for x in line.split()[1:]]
            idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
            rows.append((sum(nums), idle))
    return rows


def cpu_percent(prev: list[tuple[int, int]] | None,
                cur: list[tuple[int, int]]) -> list[float] | None:
    """Per-core busy % between two /proc/stat samples (None on first call)."""
    if not prev or len(prev) != len(cur):
        return None
    out = []
    for (t0, i0), (t1, i1) in zip(prev, cur):
        dt = t1 - t0
        out.append(round(100.0 * (1 - (i1 - i0) / dt), 1) if dt > 0 else 0.0)
    return out


def parse_throttled(raw: str | None) -> dict | None:
    if not raw or "=" not in raw:
        return None
    try:
        val = int(raw.strip().split("=", 1)[1], 16)
    except ValueError:
        return None
    now = [label for bit, label in _THROTTLE_BITS.items() if val & (1 << bit)]
    past = [label for bit, label in _THROTTLE_BITS.items() if val & (1 << (bit + 16))]
    return {"raw": hex(val), "now": now, "since_boot": past}


def _throttled(now: float) -> dict | None:
    with _load_lock:
        if now - _throttle_cache["at"] < THROTTLE_CACHE_S:
            return _throttle_cache["value"]
        _throttle_cache["at"] = now
    value = None
    exe = shutil.which("vcgencmd")
    if exe:
        try:
            r = subprocess.run([exe, "get_throttled"], capture_output=True,
                               text=True, timeout=1.0)
            value = parse_throttled(r.stdout)
        except Exception:
            value = None
    _throttle_cache["value"] = value
    return value


def robot_load(now: float | None = None, proc: Path = PROC,
               thermal: Path = THERMAL) -> dict:
    t = time.time() if now is None else now
    cur = _cpu_rows(_read(proc / "stat"))
    with _load_lock:
        per_core = cpu_percent(_cpu_prev["rows"], cur)
        _cpu_prev.update(at=t, rows=cur)
    load = (_read(proc / "loadavg") or "").split()[:3]
    mem: dict[str, int] = {}
    for line in (_read(proc / "meminfo") or "").splitlines():
        k, _, v = line.partition(":")
        if k in ("MemTotal", "MemAvailable"):
            mem[k] = int(v.split()[0]) // 1024
    try:
        temp_c = round(int((_read(thermal) or "").strip()) / 1000.0, 1)
    except ValueError:
        temp_c = None
    return {
        "cpu_per_core": per_core,
        "load_avg": [float(x) for x in load] if load else None,
        "temp_c": temp_c,
        "throttled": _throttled(t),
        "ram_mb": ({"total": mem["MemTotal"], "used": mem["MemTotal"] - mem["MemAvailable"]}
                   if len(mem) == 2 else None),
    }


def build_panel(guardian: dict | None, subconscious: dict | None,
                ambient: dict | None, snap: dict | None,
                load: dict | None, now: float | None = None) -> dict:
    t = time.time() if now is None else now
    g = guardian if isinstance(guardian, dict) else {}
    sub = subconscious if isinstance(subconscious, dict) else {}
    s = snap if isinstance(snap, dict) else {}
    since = g.get("since_ts")
    rest = sub.get("motors_at_rest")
    audio = dict(s.get("audio") or {})
    amb = ambient if isinstance(ambient, dict) else {}
    audio["mic_rms"] = amb.get("rms_now")
    return {
        "ts": t,
        "guardian": {
            "online": bool(g.get("online")),
            "state": g.get("state") or "unknown",
            "statue": bool(g.get("statue")),
            "for_s": round(t - float(since), 1) if isinstance(since, (int, float)) else None,
            "sleep_locked": bool(g.get("sleep_locked")),
            "estop": bool(g.get("motor_estop")),
            "motors": ("off" if rest is True else "on" if rest is False else None),
            "antenna_torque": s.get("antenna_torque"),
        },
        "live_feed": bool(s),
        "pipecat": s.get("pipecat"),
        "turns": list(s.get("turns") or [])[:5],
        "audio": audio,
        "load": load,
    }


def collect(state_guardian: Callable[[], Any], state_subconscious: Callable[[], Any],
            state_ambient: Callable[[], Any], read_snapshot: Callable[[], Any]) -> dict:
    def safe(fn: Callable[[], Any]) -> Any:
        try:
            return fn()
        except Exception:
            return None
    return build_panel(safe(state_guardian), safe(state_subconscious),
                       safe(state_ambient), safe(read_snapshot), safe(robot_load))
