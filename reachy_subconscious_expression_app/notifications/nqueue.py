"""JSONL-backed notification queue + the env-aware singleton picker.

Split out of the M20 god-module (M52 refactor) — PURE re-org, no behaviour
change. The `_DEFAULT_QUEUE` singleton + `default_queue()` /
`_reset_default_queue_for_testing()` live here, but the singleton STATE is
held on the package namespace (`reachy_subconscious_expression_app.
notifications._DEFAULT_QUEUE`) so the existing tests that
`monkeypatch.setattr(notif_mod, "_DEFAULT_QUEUE", ...)` keep working
unchanged. We read/write that attribute through the package module object.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from .models import (
    MAX_REANNOUNCE_COUNT,
    NotificationRequest,
    QueuedNotification,
    log,
)
from ..state_paths import persistent_path as _persistent_path


# M51 — persistent state moved off /tmp (tmpfs) onto ~/.local/state/reachy/.
# Env override (REACHY_NOTIFICATIONS_PATH) still wins so tests + advanced
# operators can redirect individual files without touching the rest.
DEFAULT_QUEUE_PATH = _persistent_path("REACHY_NOTIFICATIONS_PATH", "notifications.jsonl")


def _pkg():
    """Lazy handle on the package module object so monkeypatches that target
    `notifications._DEFAULT_QUEUE` / `notifications.snoozed_ids` are honoured
    at call time. Imported lazily to dodge an import cycle at module load."""
    import reachy_subconscious_expression_app.notifications as _n
    return _n


class NotificationQueue:
    """JSON-line file-backed queue. Multiprocess-safe enough (one writer
    expected; readers tolerate concurrent appends). For M20 we use a
    JSONL file; M20.5 will swap this for an MQTT-backed implementation."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or DEFAULT_QUEUE_PATH
        self._lock = threading.Lock()

    def enqueue(self, req: NotificationRequest, *,
                source: str | None = None) -> QueuedNotification:
        item = QueuedNotification(
            id=str(uuid4()),
            received_at=time.time(),
            request={**req.model_dump(), "source": source or req.source or "rest"},
        )
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(asdict(item)) + "\n")
        log.info("notification enqueued id=%s msg=%r", item.id[:8],
                 req.message[:60])
        return item

    def peek_undelivered(self) -> list[QueuedNotification]:
        """Return the still-pending notifications (in arrival order).

        Tolerates legacy lines with extra fields by filtering to known
        QueuedNotification keys — so a file written by an earlier schema
        (or by another app sharing the path) doesn't crash the reader.
        Lines missing required keys are skipped.
        """
        if not self.path.exists():
            return []
        known = {"id", "received_at", "request", "classified",
                 "delivered", "delivered_at",
                 "acknowledged", "acknowledged_at", "announce_count",
                 "burnedin"}
        out: list[QueuedNotification] = []
        with self._lock:
            for line in self.path.read_text().splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                if d.get("delivered"):
                    continue
                filtered = {k: d[k] for k in known if k in d}
                # Required keys; skip malformed rows
                if not all(k in filtered for k in ("id", "received_at", "request")):
                    log.warning("skipping malformed notification row: %s", list(d)[:5])
                    continue
                try:
                    out.append(QueuedNotification(**filtered))
                except Exception as e:
                    log.warning("notification row failed to instantiate: %s", e)
                    continue
        return out

    def mark_delivered(self, notification_id: str) -> bool:
        """Mark a notification delivered + increment its announce_count.
        Auto-ACKs non-urgent ones. Urgent ones still need explicit
        `mark_acknowledged(id)`. Rewrites the file."""
        return self._rewrite(notification_id, delivered=True)

    def mark_acknowledged(self, notification_id: str) -> bool:
        """M21 — explicit ACK for urgent notifications. After this, the
        subconscious will stop re-announcing on subsequent idle ticks."""
        return self._rewrite(notification_id, acknowledged=True)

    def _rewrite(self, notification_id: str, *,
                 delivered: bool = False,
                 acknowledged: bool = False) -> bool:
        if not self.path.exists():
            return False
        changed = False
        with self._lock:
            lines = self.path.read_text().splitlines()
            rewritten: list[str] = []
            for line in lines:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    rewritten.append(line)
                    continue
                if d.get("id") == notification_id:
                    if delivered:
                        was_delivered = bool(d.get("delivered"))
                        was_acked = bool(d.get("acknowledged"))
                        if not was_delivered:
                            # First delivery: flip delivered, init
                            # announce_count, auto-ACK low/medium.
                            d["delivered"] = True
                            d["delivered_at"] = time.time()
                            d["announce_count"] = (d.get("announce_count") or 0) + 1
                            urgency = (d.get("request") or {}).get("urgency") or "medium"
                            # Auto-ACK low/medium; high/critical needs explicit ACK
                            if urgency in ("low", "medium"):
                                d["acknowledged"] = True
                                d["acknowledged_at"] = d["delivered_at"]
                            # M21 fix — first delivery may already hit the cap
                            # if MAX_REANNOUNCE_COUNT is set to 1.
                            # Carve-out: `critical` (fire/leak/safety) MUST
                            # keep nagging until explicit ACK — never burns in.
                            if urgency != "critical" and d["announce_count"] >= MAX_REANNOUNCE_COUNT:
                                d["burnedin"] = True
                            changed = True
                        elif not was_acked:
                            # M21 fix — re-fire of an urgent (still-unacked)
                            # notification. Bump announce_count + delivered_at
                            # so the drainer can enforce MAX_REANNOUNCE_COUNT
                            # and the exponential backoff schedule. Preserves
                            # the legacy idempotency contract for already-
                            # acknowledged rows (those return False).
                            d["delivered_at"] = time.time()
                            d["announce_count"] = (d.get("announce_count") or 0) + 1
                            urgency = (d.get("request") or {}).get("urgency") or "medium"
                            # Carve-out: `critical` (fire/leak/safety) MUST
                            # keep nagging until explicit ACK — never burns in.
                            if urgency != "critical" and d["announce_count"] >= MAX_REANNOUNCE_COUNT:
                                d["burnedin"] = True
                            changed = True
                        # else: delivered + already acked → no-op (idempotent).
                    if acknowledged and not d.get("acknowledged"):
                        d["acknowledged"] = True
                        d["acknowledged_at"] = time.time()
                        changed = True
                rewritten.append(json.dumps(d))
            self.path.write_text("\n".join(rewritten) + "\n")
        return changed

    def peek_due_for_announce(self) -> list[QueuedNotification]:
        """M21 — return notifications that still need attention:
        urgent + unacknowledged (re-announce on next idle tick), OR
        pending (never delivered).

        M21 fix (2026-05-17):
          - Filters out notifications where `burnedin` is True (hit the
            MAX_REANNOUNCE_COUNT cap).
          - Filters out notifications currently snoozed via the per-id
            snooze list (see `snooze_notification` / `snoozed_ids`).
            They stay in pending / still ACKable; the auto-re-fire path
            just ignores them until the snooze expires.
        """
        all_items = self.peek_undelivered()
        snoozed = _pkg().snoozed_ids()
        if not self.path.exists():
            return [it for it in all_items if it.id not in snoozed]
        urgent_unacked: list[QueuedNotification] = []
        known = {"id", "received_at", "request", "classified",
                 "delivered", "delivered_at",
                 "acknowledged", "acknowledged_at", "announce_count",
                 "burnedin"}
        with self._lock:
            for line in self.path.read_text().splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                if not d.get("delivered"):
                    continue   # already in all_items
                if d.get("acknowledged"):
                    continue   # done
                if d.get("burnedin"):
                    continue   # hit re-announce cap; quiescent until ACK
                # Only urgent ones loop until ACK
                urgency = (d.get("request") or {}).get("urgency") or "medium"
                if urgency not in ("high", "critical"):
                    continue
                filtered = {k: d[k] for k in known if k in d}
                if all(k in filtered for k in ("id", "received_at", "request")):
                    try:
                        urgent_unacked.append(QueuedNotification(**filtered))
                    except Exception:
                        continue
        combined = all_items + urgent_unacked
        return [it for it in combined if it.id not in snoozed]

    def stats(self) -> dict:
        if not self.path.exists():
            return {"total": 0, "pending": 0, "delivered": 0}
        total = pending = delivered = 0
        with self._lock:
            for line in self.path.read_text().splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                total += 1
                if d.get("delivered"):
                    delivered += 1
                else:
                    pending += 1
        return {"total": total, "pending": pending, "delivered": delivered}


# Singleton for the running app. Typed loosely (object) because the env-aware
# picker below may return an MQTTNotificationQueue (a structural-parity class
# living in `notifications_mqtt`) — we don't want a hard import here and a
# straight `NotificationQueue | None` annotation would lie to type-checkers.
#
# NOTE (M52): the authoritative singleton storage is the package attribute
# `reachy_subconscious_expression_app.notifications._DEFAULT_QUEUE`. This
# module-level binding is exported into the package by __init__ and kept in
# sync there; `default_queue()` reads/writes through the package object so a
# test `monkeypatch.setattr(notif_mod, "_DEFAULT_QUEUE", ...)` is observed.
_DEFAULT_QUEUE: "NotificationQueue | None" = None


def default_queue() -> "NotificationQueue":
    """Return the process-wide notification queue (singleton).

    M20.5 — env-aware picker:
      * `MQTT_HOST` UNSET (the default) → JSONL queue, exactly as before.
        No new imports, no behavior change for the 105 existing tests.
      * `MQTT_HOST` SET → attempt to construct + connect an
        `MQTTNotificationQueue`. On success it becomes the singleton.
        On any failure (paho missing, connect timeout, broker refusal),
        log a WARN and fall back to JSONL so the robot keeps working.

    The selection happens ONCE at first call. If MQTT was picked at
    startup and the broker later dies, paho's `loop_start` will keep
    auto-reconnecting under us — we do NOT swap queues mid-process.
    Tests that need to re-pick (e.g. they set `MQTT_HOST` mid-run) must
    call `_reset_default_queue_for_testing()`.
    """
    import os
    n = _pkg()
    if getattr(n, "_DEFAULT_QUEUE", None) is not None:
        return n._DEFAULT_QUEUE

    if os.environ.get("MQTT_HOST"):
        try:
            # Local import: keeps the JSONL-only happy path free of any
            # paho dependency at module import time.
            from ..notifications_mqtt import MQTTNotificationQueue
            mq = MQTTNotificationQueue(connect=False)
            if mq.connect():
                log.info("default_queue: using MQTT (host=%s)",
                         os.environ.get("MQTT_HOST"))
                n._DEFAULT_QUEUE = mq
                return n._DEFAULT_QUEUE
            log.warning(
                "default_queue: MQTT_HOST=%s set but connect() returned False; "
                "falling back to JSONL queue",
                os.environ.get("MQTT_HOST"),
            )
        except Exception as e:
            log.warning(
                "default_queue: MQTT_HOST=%s set but MQTT setup raised %s; "
                "falling back to JSONL queue",
                os.environ.get("MQTT_HOST"), e,
            )

    n._DEFAULT_QUEUE = NotificationQueue()
    return n._DEFAULT_QUEUE


def _reset_default_queue_for_testing() -> None:
    """Clear the cached singleton so the next `default_queue()` re-picks
    based on the current environment. Test-only helper — production code
    has no reason to call this."""
    _pkg()._DEFAULT_QUEUE = None
