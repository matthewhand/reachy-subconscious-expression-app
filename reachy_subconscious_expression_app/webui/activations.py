"""M50.3.1 — unified activations timeline.

A single, read-only aggregator that merges recent *activation events* from
several already-existing subsystem contracts into one chronological
"what just happened" feed for the Signals tab. Every event is normalised
to the same tiny shape::

    {"ts": float, "kind": str, "label": str, "source": str}

* ``ts``     — UNIX epoch seconds (float); used to sort newest-first.
* ``kind``   — coarse category that drives the row colour in the UI:
               ``wake`` / ``notify`` / ``guard`` / ``quiet`` / ``state``.
* ``label``  — one short human-readable line ("heard: turn on the lights",
               "announced: dinner is ready", "guard engaged", …).
* ``source`` — the producing subsystem / contract, e.g. ``transcript``,
               ``notifications``, ``ambient-noise-auto``, ``guardian``.

DESIGN — failure isolation, NO new write surface
------------------------------------------------
Each source-reader is wrapped in its own ``_safe_source`` call: a missing,
unreadable, or malformed contract contributes *nothing* and never raises,
so a single broken file can never take the timeline (or the endpoint) down.
Nothing here writes — every contract is read through the same paths its
producer publishes to (env-overridable, so tests redirect them to tmp).

TIMESTAMP AVAILABILITY (documented per source)
----------------------------------------------
* ``transcript``         — full per-event history (each row carries ``ts``).
* ``notifications``      — full history: delivered rows carry ``delivered_at``
                           (the announce time); we key off that.
* ``ambient-noise-auto`` — full history: the M50.2 auto-quiet JSONL log keys
                           each activation by ``ts``.
* ``guardian``           — NO transition history: the guardian publishes a
                           single *current-state* snapshot, so we can only
                           synthesise the CURRENT state transition and the
                           CURRENT guard-mode posture, each timestamped by the
                           snapshot's ``since_ts``. (Documented limitation — a
                           transition history would need a producer-side log
                           this milestone does not add.)
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Callable

from .. import live_contracts

log = logging.getLogger("webui")

# Bound on the merged feed. The Signals tab renders a compact strip, not an
# archive, so ~50 most-recent events across all sources is plenty.
DEFAULT_LIMIT = 50

# Per-source read caps so one chatty contract (e.g. the transcript ring) can't
# crowd the merge before the final newest-first trim. Each is read up to its
# cap, then everything is merged and bounded to ``limit``.
_TRANSCRIPT_READ_CAP = 50
_NOTIFY_READ_CAP = 50
_AUTO_QUIET_READ_CAP = 50


def _safe_source(fn: Callable[[], list[dict]]) -> list[dict]:
    """Run one source-reader, returning [] on ANY failure.

    This is the per-source isolation primitive: a missing or corrupt contract
    file logs (so failures stay visible) and contributes nothing, rather than
    propagating an exception up through the merge and the endpoint."""
    try:
        out = fn()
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
# Source readers — each returns a list of normalised {ts, kind, label, source}
# events, oldest-or-newest order irrelevant (the caller re-sorts globally).
# --------------------------------------------------------------------------


def _from_transcript() -> list[dict]:
    """Heard-utterance events from the live transcript ring.

    Each ``role == "user"`` row with text is a thing the robot HEARD after a
    wake fired — the closest timestamped proxy we have for "wake-word fired".
    Assistant/announce rows are surfaced too (kind ``state``) when they carry
    an ``announce_text`` so the feed shows the spoken reply."""
    events = live_contracts.read_transcript_events(limit=_TRANSCRIPT_READ_CAP)
    out: list[dict] = []
    for ev in events:
        if not isinstance(ev, dict):
            continue
        ts = ev.get("ts")
        if not isinstance(ts, (int, float)):
            continue
        role = ev.get("role")
        text = ev.get("text")
        if role == "user" and text:
            out.append({
                "ts": float(ts),
                "kind": "wake",
                "label": "heard: " + _clip(text),
                "source": "transcript",
            })
        elif ev.get("announce_text"):
            out.append({
                "ts": float(ts),
                "kind": "state",
                "label": "spoke: " + _clip(ev.get("announce_text")),
                "source": "transcript",
            })
    return out


def _notifications_file() -> Path:
    """The JSONL queue file the notification queue reads/writes. Resolved the
    SAME way ``notifications.nqueue`` resolves it (env override wins) so this
    reader and the producer never drift."""
    from ..notifications.nqueue import DEFAULT_QUEUE_PATH
    return Path(os.environ.get("REACHY_NOTIFICATIONS_PATH", str(DEFAULT_QUEUE_PATH)))


def _from_notifications() -> list[dict]:
    """Drained/announced notification events from the queue's JSONL.

    A *delivered* row is one the subconscious announced; we key the event off
    ``delivered_at`` (announce time). We read the file directly (read-only)
    rather than via the queue object so we see delivered/terminal rows that
    ``peek_undelivered`` filters out. Narrator-history rows (a different schema
    sharing the file) are skipped."""
    path = _notifications_file()
    if not path.exists():
        return []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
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
        req = d.get("request") if isinstance(d.get("request"), dict) else {}
        msg = req.get("message") or (d.get("classified") or {}).get("announce")
        rows.append({
            "ts": float(ts),
            "kind": "notify",
            "label": "announced: " + _clip(msg or "(notification)"),
            "source": "notifications",
        })
    rows.sort(key=lambda r: r["ts"], reverse=True)
    return rows[:_NOTIFY_READ_CAP]


def _auto_quiet_history_file() -> Path:
    """The M50.2 auto-quiet activation JSONL. Resolved the same way the
    producer (``auto_quiet.AUTO_QUIET_HISTORY_FILE``) does — env override
    wins so tests redirect it to tmp."""
    from .. import auto_quiet
    return Path(os.environ.get(
        "REACHY_AUTO_QUIET_HISTORY_FILE", str(auto_quiet.AUTO_QUIET_HISTORY_FILE)
    ))


def _from_auto_quiet() -> list[dict]:
    """Auto-quiet activations — each time the M50.2 controller flipped quiet
    mode on because the room got loud (``source == "ambient-noise-auto"``).
    The JSONL log keys each row by ``ts``."""
    path = _auto_quiet_history_file()
    if not path.exists():
        return []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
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
        cls = str(row.get("classification") or "loud")
        out.append({
            "ts": float(ts),
            "kind": "quiet",
            "label": "auto-quiet (" + cls + ")",
            "source": "ambient-noise-auto",
        })
    return out


def _from_guardian() -> list[dict]:
    """Current guardian state-transition + guard-mode posture.

    The guardian publishes a SINGLE snapshot (no transition history), so this
    contributes at most two synthetic events, each timestamped by the
    snapshot's ``since_ts`` (when the current state was entered):

      * the current lifecycle state (LISTENING / SPEAKING / SLEEPING / …),
      * the guard-mode posture IF currently engaged (M86 ``guard_mode_engaged``).

    A missing/offline guardian file contributes nothing."""
    snap = live_contracts.read_guardian_state()
    if not isinstance(snap, dict):
        return []
    since = snap.get("since_ts")
    if not isinstance(since, (int, float)):
        since = snap.get("updated_at")
    if not isinstance(since, (int, float)):
        return []
    out: list[dict] = []
    state = snap.get("state")
    if state:
        out.append({
            "ts": float(since),
            "kind": "state",
            "label": "guardian → " + _clip(state, 24),
            "source": "guardian",
        })
    if snap.get("guard_mode_engaged"):
        out.append({
            "ts": float(since),
            "kind": "guard",
            "label": "guard engaged",
            "source": "guardian",
        })
    return out


_SOURCES: tuple[Callable[[], list[dict]], ...] = (
    _from_transcript,
    _from_notifications,
    _from_auto_quiet,
    _from_guardian,
)


def merge_activations(limit: int = DEFAULT_LIMIT) -> list[dict]:
    """Merge every source's events into one newest-first feed, bounded.

    Each source is read under its own ``_safe_source`` guard, so a single
    broken contract degrades to "no rows from that source" rather than an
    exception. The merged list is sorted by ``ts`` descending (newest first)
    and trimmed to ``limit``."""
    merged: list[dict] = []
    for reader in _SOURCES:
        merged.extend(_safe_source(reader))
    merged.sort(key=lambda e: e.get("ts") or 0.0, reverse=True)
    if limit is not None and limit >= 0:
        merged = merged[:limit]
    return merged
