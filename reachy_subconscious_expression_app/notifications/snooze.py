"""M21 fix — per-id snooze list.

Split out of the M20 god-module (M52 refactor) — PURE re-org, no behaviour
change.

`/notify/snooze/{id}` and `/notify/snooze_all` write here. The drainer
reads `snoozed_ids()` and filters them out of peek_due_for_announce.
Snooze entries expire automatically (file is rewritten on every set).

`NOTIFY_SNOOZE_FILE` is re-exported on the package; `_snooze_file()` reads it
back through the package object so the existing
`monkeypatch.setattr(notif_mod, "NOTIFY_SNOOZE_FILE", p)` tests keep working.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from .models import log
from ..core.state_paths import persistent_path as _persistent_path


NOTIFY_SNOOZE_FILE = _persistent_path(
    "REACHY_NOTIFY_SNOOZE_FILE", "notify-snooze.json"
)
DEFAULT_SNOOZE_S = 3600           # 1 hour
DEFAULT_SNOOZE_ALL_S = 1800       # 30 minutes


def _pkg():
    """Lazy package handle so `monkeypatch.setattr(notif_mod,
    "NOTIFY_SNOOZE_FILE", p)` (and `_DEFAULT_QUEUE`) are observed at call
    time."""
    import reachy_subconscious_expression_app.notifications as _n
    return _n


def _snooze_file() -> Path:
    """Indirection so tests can monkeypatch NOTIFY_SNOOZE_FILE."""
    return getattr(_pkg(), "NOTIFY_SNOOZE_FILE", NOTIFY_SNOOZE_FILE)


def _load_snooze_map() -> dict[str, float]:
    """Read the on-disk {id: snooze_until_ts} map. Best-effort: returns
    {} on missing / unreadable / bad-JSON. Expired entries are dropped on
    read so callers see a clean view."""
    p = _snooze_file()
    if not p.exists():
        return {}
    try:
        raw = p.read_text()
        data = json.loads(raw)
        if not isinstance(data, dict):
            return {}
    except Exception:
        return {}
    now = time.time()
    out: dict[str, float] = {}
    for k, v in data.items():
        try:
            ts = float(v)
        except Exception:
            continue
        if ts > now:
            out[str(k)] = ts
    return out


def _save_snooze_map(m: dict[str, float]) -> None:
    """Atomic write of the snooze map via tmp+rename. Best-effort."""
    p = _snooze_file()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        with open(tmp, "w", encoding="utf-8") as _f:
            _f.write(json.dumps(m))
            _f.flush()
            os.fsync(_f.fileno())
        tmp.replace(p)
    except Exception:
        log.debug("snooze map persist failed", exc_info=True)


def snoozed_ids() -> set[str]:
    """Return the set of notification ids currently snoozed (ts in the
    future). Auto-prunes expired entries from disk as a side effect when
    any have lapsed since the file was last written."""
    m = _load_snooze_map()
    return set(m.keys())


def snooze_notification(notification_id: str,
                        seconds: int = DEFAULT_SNOOZE_S) -> float:
    """Snooze a single notification id for `seconds`. Returns the new
    `snooze_until` epoch."""
    m = _load_snooze_map()
    until = time.time() + float(seconds)
    m[str(notification_id)] = until
    _save_snooze_map(m)
    log.info("notify snoozed: id=%s until=%.0f (%ds)",
             notification_id[:8] if isinstance(notification_id, str)
             else notification_id, until, seconds)
    return until


def snooze_all_pending(seconds: int = DEFAULT_SNOOZE_ALL_S,
                       *, notif_queue=None) -> tuple[int, float]:
    """Snooze every currently-due notification for `seconds`. Returns
    `(count_snoozed, snooze_until)`. Uses the default_queue() unless a
    notif_queue is passed explicitly (tests pass their own queue)."""
    q = notif_queue if notif_queue is not None else _pkg().default_queue()
    try:
        due = q.peek_due_for_announce()
    except Exception:
        log.exception("snooze_all: peek_due_for_announce failed")
        return (0, time.time())
    m = _load_snooze_map()
    until = time.time() + float(seconds)
    count = 0
    for item in due:
        if item.id in m and m[item.id] >= until:
            continue
        m[item.id] = until
        count += 1
    _save_snooze_map(m)
    log.info("notify snoozed_all: count=%d until=%.0f (%ds)",
             count, until, seconds)
    return (count, until)


def clear_snooze(notification_id: str | None = None) -> int:
    """Clear snooze for one id, or (if id is None) every id. Returns the
    number of entries removed."""
    m = _load_snooze_map()
    if notification_id is None:
        n = len(m)
        m.clear()
    else:
        n = 1 if str(notification_id) in m else 0
        m.pop(str(notification_id), None)
    _save_snooze_map(m)
    return n
