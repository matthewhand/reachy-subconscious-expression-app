"""M50.3.1 — unified activations timeline.

A single, read-only aggregator that merges recent *activation events* from
several already-existing subsystem contracts (plus the two new M50.3.1
persistent ledgers) into one chronological "what just happened" feed for the
Signals tab. Every event is normalised to the same small shape::

    {"ts": float, "kind": str, "label": str, "detail": dict, "source": str}

* ``ts``     — UNIX epoch seconds (float); used to sort newest-first.
* ``kind``   — coarse category that drives the row colour in the UI:
               ``wake`` / ``notify`` / ``quiet`` / ``state``.
* ``label``  — one short human-readable line ("wake: okay_nabu",
               "announced: dinner is ready", "LISTENING -> SPEAKING", ...).
* ``detail`` — a small dict of structured per-kind fields the list view
               renders in full (notifications: message + source + urgency;
               wake: model + score; auto-quiet: rms_avg_at_trigger; state
               transitions: from + to + reason). Always a dict (never None).
* ``source`` — the producing subsystem / contract, e.g. ``wakewords``,
               ``notifications``, ``ambient-noise-auto``, ``guardian``.

DESIGN — failure isolation, read-only over existing + the new ledgers
---------------------------------------------------------------------
Each source-reader is wrapped in its own ``_safe_source`` call: a missing,
unreadable, or malformed contract contributes *nothing* and never raises,
so a single broken file can never take the timeline (or the endpoint) down.
This module never writes — it reads each contract through the same paths its
producer publishes to (env-overridable, so tests redirect them to tmp).

SOURCES + AVAILABILITY (documented per source)
----------------------------------------------
* ``wakewords``          — NEW M50.3.1 persistent ledger
                           (``wake-event-history.jsonl``): the guardian
                           appends ``{ts, model, score, state}`` on every
                           wake fire. Full history (carries ``score``).
* ``notifications``      — full history: delivered rows carry ``delivered_at``
                           (the announce time); we key off that and surface
                           the message + source + urgency.
* ``ambient-noise-auto`` — full history: the M50.2 auto-quiet JSONL log keys
                           each activation by ``ts`` + carries the RMS at
                           trigger.
* ``guardian``           — NEW M50.3.1 persistent ledger
                           (``guardian-state-history.jsonl``): the guardian
                           appends ``{ts, from, to, reason}`` on EVERY
                           lifecycle transition (incl. the guard engage /
                           disengage that ride the same state machine). Full
                           transition history — replaces the M50.3.1-first-cut
                           current-snapshot-only approximation.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Callable

from ..core import live_contracts

log = logging.getLogger("webui")

# Bound on the merged feed. The Signals tab renders a compact strip + a
# last-~20 detail list, so ~50 most-recent events across all sources is plenty.
DEFAULT_LIMIT = 50

# Per-source read caps so one chatty contract can't crowd the merge before the
# final newest-first trim. Each is read up to its cap, then everything is
# merged and bounded to ``limit``.
_WAKE_READ_CAP = 50
_NOTIFY_READ_CAP = 50
_AUTO_QUIET_READ_CAP = 50
_STATE_READ_CAP = 50


def _safe_source(fn: Callable[..., list[dict]], *args, **kwargs) -> list[dict]:
    """Run one source-reader, returning [] on ANY failure.

    This is the per-source isolation primitive: a missing or corrupt contract
    file logs (so failures stay visible) and contributes nothing, rather than
    propagating an exception up through the merge and the endpoint."""
    try:
        out = fn(*args, **kwargs)
        return out if isinstance(out, list) else []
    except Exception:
        log.exception("activations: source %s failed", getattr(fn, "__name__", fn))
        return []


def _clip(text: Any, n: int = 80) -> str:
    """Coerce to a short single-line string for a row label."""
    s = str(text if text is not None else "")
    s = " ".join(s.split())  # collapse whitespace/newlines
    return s if len(s) <= n else s[: n - 1] + "…"


# --------------------------------------------------------------------------
# Source readers — each returns a list of normalised
# {ts, kind, label, detail, source} events. Order within a source is
# irrelevant (the caller re-sorts globally). Each accepts an optional
# ``since_s`` window so the merge can pre-filter at read time.
# --------------------------------------------------------------------------


def _from_wake_events(since_s: float | None = None) -> list[dict]:
    """Wake-word fires from the M50.3.1 persistent ledger.

    Each row is a real detection the guardian logged: model-name + detection
    score + the lifecycle state the robot was in when it fired."""
    events = live_contracts.read_wake_events(since_s=since_s, limit=_WAKE_READ_CAP)
    out: list[dict] = []
    for ev in events:
        if not isinstance(ev, dict):
            continue
        ts = ev.get("ts")
        if not isinstance(ts, (int, float)):
            continue
        model = str(ev.get("model") or "?")
        score = ev.get("score")
        score = float(score) if isinstance(score, (int, float)) else None
        out.append({
            "ts": float(ts),
            "kind": "wake",
            "label": "wake: " + _clip(model, 40),
            "detail": {
                "model": model,
                "score": score,
                "state": (str(ev.get("state")) if ev.get("state") else None),
            },
            "source": "wakewords",
        })
    return out


def _notifications_file() -> Path:
    """The JSONL queue file the notification queue reads/writes. Resolved the
    SAME way ``notifications.nqueue`` resolves it (env override wins) so this
    reader and the producer never drift."""
    from ..notifications.nqueue import DEFAULT_QUEUE_PATH
    return Path(os.environ.get("REACHY_NOTIFICATIONS_PATH", str(DEFAULT_QUEUE_PATH)))


def _from_notifications(since_s: float | None = None) -> list[dict]:
    """Announced notification events from the queue's JSONL.

    A *delivered* row is one the subconscious announced; we key the event off
    ``delivered_at`` (announce time). We read the file directly (read-only)
    rather than via the queue object so we see delivered/terminal rows that
    ``peek_undelivered`` filters out. Narrator-history rows (a different schema
    sharing the file) are skipped. ``detail`` carries the full message +
    source + urgency the list view renders."""
    import time as _time
    path = _notifications_file()
    if not path.exists():
        return []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    cutoff = (_time.time() - float(since_s)) if since_s is not None else None
    rows: list[dict] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        # Narrator broadcast-history rows have no id and carry desire_ids /
        # aphorism — not a queued notification. Skip them.
        if "id" not in d and ("desire_ids" in d or "aphorism" in d):
            continue
        if not d.get("delivered"):
            continue
        ts = d.get("delivered_at")
        if not isinstance(ts, (int, float)):
            continue
        if cutoff is not None and float(ts) < cutoff:
            continue
        req = d.get("request") if isinstance(d.get("request"), dict) else {}
        classified = d.get("classified") if isinstance(d.get("classified"), dict) else {}
        msg = req.get("message") or classified.get("announce") or "(notification)"
        src = req.get("source")
        urgency = req.get("urgency") or classified.get("urgency")
        rows.append({
            "ts": float(ts),
            "kind": "notify",
            "label": "announced: " + _clip(msg),
            "detail": {
                "message": str(msg),
                "source": (str(src) if src else None),
                "urgency": (str(urgency) if urgency else None),
            },
            "source": "notifications",
        })
    rows.sort(key=lambda r: r["ts"], reverse=True)
    return rows[:_NOTIFY_READ_CAP]


def _auto_quiet_history_file() -> Path:
    """The M50.2 auto-quiet activation JSONL. Resolved the same way the
    producer (``auto_quiet.AUTO_QUIET_HISTORY_FILE``) does — env override
    wins so tests redirect it to tmp."""
    from ..behaviours import auto_quiet
    return Path(os.environ.get(
        "REACHY_AUTO_QUIET_HISTORY_FILE", str(auto_quiet.AUTO_QUIET_HISTORY_FILE)
    ))


def _from_auto_quiet(since_s: float | None = None) -> list[dict]:
    """Auto-quiet activations — each time the M50.2 controller flipped quiet
    mode on because the room got loud (``source == "ambient-noise-auto"``).
    The JSONL log keys each row by ``ts`` + carries the RMS at trigger."""
    import time as _time
    path = _auto_quiet_history_file()
    if not path.exists():
        return []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    cutoff = (_time.time() - float(since_s)) if since_s is not None else None
    out: list[dict] = []
    for line in lines[-_AUTO_QUIET_READ_CAP:]:
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        ts = row.get("ts")
        if not isinstance(ts, (int, float)):
            continue
        if cutoff is not None and float(ts) < cutoff:
            continue
        cls = str(row.get("classification") or "loud")
        rms = row.get("rms_avg_at_trigger")
        rms = float(rms) if isinstance(rms, (int, float)) else None
        dur = row.get("duration_s")
        dur = float(dur) if isinstance(dur, (int, float)) else None
        out.append({
            "ts": float(ts),
            "kind": "quiet",
            "label": "auto-quiet (" + cls + ")",
            "detail": {
                "classification": cls,
                "rms_avg_at_trigger": rms,
                "duration_s": dur,
            },
            "source": "ambient-noise-auto",
        })
    return out


def _from_state_history(since_s: float | None = None) -> list[dict]:
    """Guardian lifecycle transitions from the M50.3.1 persistent ledger.

    The guardian appends ``{ts, from, to, reason}`` on EVERY transition, so
    this is a full history (sleep/wake + every LISTENING/SPEAKING hop, plus
    the guard engage/disengage that ride the same state machine). ``detail``
    carries from + to + reason for the list view."""
    events = live_contracts.read_guardian_state_history(
        since_s=since_s, limit=_STATE_READ_CAP,
    )
    out: list[dict] = []
    for ev in events:
        if not isinstance(ev, dict):
            continue
        ts = ev.get("ts")
        if not isinstance(ts, (int, float)):
            continue
        frm = str(ev.get("from") or "?")
        to = str(ev.get("to") or "?")
        reason = ev.get("reason")
        out.append({
            "ts": float(ts),
            "kind": "state",
            "label": frm + " → " + to,
            "detail": {
                "from": frm,
                "to": to,
                "reason": (str(reason) if reason else None),
            },
            "source": "guardian",
        })
    return out


_SOURCES: tuple[Callable[..., list[dict]], ...] = (
    _from_wake_events,
    _from_notifications,
    _from_auto_quiet,
    _from_state_history,
)


def merge_activations(
    limit: int = DEFAULT_LIMIT, *, since_s: float | None = None,
) -> list[dict]:
    """Merge every source's events into one newest-first feed, bounded.

    Each source is read under its own ``_safe_source`` guard, so a single
    broken contract degrades to "no rows from that source" rather than an
    exception. ``since_s`` (when given) keeps only events within the last N
    seconds — the 1 h / 6 h / 24 h window the Signals tab selects. The merged
    list is sorted by ``ts`` descending (newest first) and trimmed to
    ``limit``. Every event carries a ``detail`` dict (never None)."""
    merged: list[dict] = []
    for reader in _SOURCES:
        merged.extend(_safe_source(reader, since_s=since_s))
    merged.sort(key=lambda e: e.get("ts") or 0.0, reverse=True)
    if limit is not None and limit >= 0:
        merged = merged[:limit]
    return merged
