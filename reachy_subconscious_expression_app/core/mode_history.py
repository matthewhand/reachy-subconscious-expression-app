"""Bounded, read-only Glance history backed by actual mode and policy changes."""
from __future__ import annotations

import json
import math
import re
import time
from pathlib import Path

from . import live_contracts
from .state_paths import persistent_path

WINDOW_S = 24 * 3600
RETENTION_S = 48 * 3600
MAX_EVENTS = 2048
_MODES = frozenset({"sleep", "statue", "statue_rest", "chat", "guard", "active", "unknown"})
_REASONS = frozenset({
    "boot", "idle", "llm_tool", "webui", "operator", "wake_word", "wave",
    "noise", "schedule", "timed_sleep", "motor_rest", "motor_wake", "estop",
    "chat_start", "chat_end", "guard", "look_at", "other",
})
_WAKE_SOURCES = frozenset({"wake_word", "wave", "noise"})
_MODEL_ID = re.compile(r"[A-Za-z0-9_-]{1,48}\Z")


def path() -> Path:
    return persistent_path("REACHY_MODE_HISTORY_FILE", "mode-history.jsonl")


def _valid_number(value) -> bool:
    try:
        return type(value) in (float, int) and math.isfinite(value)
    except OverflowError:
        return False


def _read(file: Path) -> list[dict]:
    rows = []
    try:
        with file.open(encoding="utf-8", errors="replace") as source:
            # Writers produce short records. Bound the work even with a damaged ledger.
            data = source.read(MAX_EVENTS * 512)
    except OSError:
        return rows
    for line in data.splitlines():
        if len(line) > 512:
            continue
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(row, dict) or not _valid_number(row.get("ts")):
            continue
        kind = row.get("kind")
        event = {"kind": kind, "ts": row["ts"]}
        if kind == "mode":
            before, after, reason = row.get("from"), row.get("to"), row.get("reason")
            if (not isinstance(before, str) or before not in _MODES
                    or not isinstance(after, str) or after not in _MODES
                    or not isinstance(reason, str) or reason not in _REASONS):
                continue
            event.update({"from": before, "to": after, "reason": reason})
        elif kind == "wake":
            source = row.get("source")
            if not isinstance(source, str) or source not in _WAKE_SOURCES:
                continue
            event["source"] = source
            model, score = row.get("model"), row.get("score")
            if isinstance(model, str) and _MODEL_ID.fullmatch(model):
                event["model"] = model
            if _valid_number(score) and 0 <= score <= 1:
                event["score"] = score
        elif kind in ("cap", "quiet"):
            active = row.get("active")
            if type(active) is not bool:
                continue
            event["active"] = active
            volume = row.get("volume_pct")
            if kind == "cap" and active and type(volume) is int and 0 <= volume <= 100:
                event["volume_pct"] = volume
        else:
            continue
        rows.append(event)
    return rows


def _record(kind: str, fields: dict, *, ts: float | None = None) -> bool:
    now = time.time()
    ts = now if ts is None else ts
    if not _valid_number(ts) or not now - RETENTION_S <= ts <= now:
        return False
    try:
        file = path()
        with live_contracts._flock_ctx(file):
            rows = [row for row in _read(file) if now - RETENTION_S <= row["ts"] <= now]
            if kind != "wake":
                previous = next((row for row in reversed(rows)
                                 if row["kind"] == kind and row["ts"] <= ts), {})
                if (fields.get("reason") != "boot" and previous
                        and all(previous.get(key) == value for key, value in fields.items())):
                    return True
                if kind == "mode":
                    if previous.get("to") == fields["to"] and fields["reason"] != "boot":
                        return True
                    fields = {"from": previous.get("to", "unknown"), **fields}
            rows.append({"kind": kind, "ts": ts, **fields})
            rows.sort(key=lambda row: row["ts"])
            return live_contracts._atomic_write_text(
                file, "".join(json.dumps(row, allow_nan=False) + "\n" for row in rows[-MAX_EVENTS:]),
            )
    except (OSError, ValueError):
        return False


def mode(value: str, reason: str, *, ts: float | None = None) -> bool:
    if value not in _MODES:
        return False
    return _record("mode", {"to": value, "reason": reason if reason in _REASONS else "other"}, ts=ts)


def wake(source: str, *, model: str | None = None, score=None, ts: float | None = None) -> bool:
    if source not in _WAKE_SOURCES:
        return False
    fields = {"source": source}
    if isinstance(model, str) and _MODEL_ID.fullmatch(model):
        fields["model"] = model
    if _valid_number(score) and 0 <= score <= 1:
        fields["score"] = score
    return _record("wake", fields, ts=ts)


def policy(kind: str, active: bool, *, volume_pct: int | None = None, ts: float | None = None) -> bool:
    if kind not in ("quiet", "cap"):
        return False
    fields = {"active": bool(active)}
    if kind == "cap" and active and type(volume_pct) is int and 0 <= volume_pct <= 100:
        fields["volume_pct"] = volume_pct
    return _record(kind, fields, ts=ts)


def read(*, now: float | None = None, since_s: int = WINDOW_S, limit: int = MAX_EVENTS) -> dict:
    now = time.time() if now is None else now
    since = now - since_s
    # Writers replace the whole file atomically. An open descriptor sees
    # a complete old or new snapshot and does not wait for the writer lock.
    try:
        rows = _read(path())
    except OSError:
        rows = []
    rows = sorted((row for row in rows if now - RETENTION_S <= row["ts"] <= now),
                  key=lambda row: row["ts"])
    current = [row for row in rows if row["ts"] >= since]
    events = current[-limit:]
    anchors = {}
    for row in rows:
        if row["ts"] >= since:
            break
        if row["kind"] != "wake":
            anchors[row["kind"]] = row
    return {"start": since, "end": now, "anchors": list(anchors.values()),
            "events": events, "truncated": len(current) > limit}


def trigger(reason: str, *, default: str = "other") -> str:
    """Reduce internal control reasons to safe labels for the household UI."""
    tokens = reason.lower().split(":")
    if "boot" in tokens:
        return "boot"
    if "schedule" in tokens:
        return "schedule"
    if "timed" in tokens:
        return "timed_sleep"
    if any(token.startswith("wakeword") for token in tokens):
        return "wake_word"
    if tokens[0] == "noise":
        return "noise"
    if "wave" in tokens:
        return "wave"
    if "voice" in tokens or "voice-lock" in tokens:
        return "llm_tool"
    if any(token.startswith(("idle", "return-to-sleep", "no_person")) for token in tokens):
        return "idle"
    if "request" in tokens or "webui" in tokens:
        return "webui"
    if "manual" in tokens:
        return "operator"
    return default


def guard_trigger(source: str) -> str:
    if source in ("boot", "webui"):
        return source
    return "guard" if source in ("sleep", "manual", "request") else "wake_word"
