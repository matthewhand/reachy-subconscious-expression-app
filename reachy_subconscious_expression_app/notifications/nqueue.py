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
import os
import threading
import time

try:
    import fcntl
except ImportError:  # pragma: no cover - non-Linux only
    fcntl = None  # type: ignore[assignment]
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from .models import (
    NotificationRequest,
    QueuedNotification,
    effective_urgency,
    log,
    reannounce_exhausted,
)
from ..core.state_paths import persistent_path as _persistent_path

# Emit the "no fcntl" warning at most once per process, not once per call.
_warned_no_fcntl = False


# M51 — persistent state moved off /tmp (tmpfs) onto ~/.local/state/reachy/.
# Env override (REACHY_NOTIFICATIONS_PATH) still wins so tests + advanced
# operators can redirect individual files without touching the rest.
DEFAULT_QUEUE_PATH = _persistent_path("REACHY_NOTIFICATIONS_PATH", "notifications.jsonl")


# ---- M24 fix (bug 11) — compaction / retention for terminal rows ---------
#
# The JSONL queue was append-only: enqueue() adds a line, _rewrite() flips
# flags but ALWAYS rewrote the SAME line count, and nothing ever removed a
# fully-resolved row. On the folded app the subconscious speaks ambient
# aphorisms / notifications / narrator lines continuously, and the WebUI
# narrator-broadcast endpoint appends to the SAME file, so it grew without
# bound on the SD card while every drain tick re-read the whole file (O(n)).
#
# Fix: whenever _rewrite() runs, drop the OLDEST *fully-resolved* rows beyond
# a retention policy. A row is "terminal" (safe to reclaim) once it is
# delivered AND acknowledged — at that point peek_undelivered() (skips
# delivered) and peek_due_for_announce() (skips acknowledged) already ignore
# it forever, and `burnedin` no longer matters (an acknowledged row never
# re-announces regardless). This is intentionally a SUPERSET-safe predicate:
# pending rows and delivered-but-unacked rows (high/critical awaiting an ACK,
# including burned-in-but-unacked ones) are NEVER pruned, so no peek_* path
# ever loses a row it still needs. We keep at most REACHY_NOTIFY_HISTORY_MAX
# most-recent terminal rows (by file/arrival order) and, if an age cap is
# configured, additionally drop terminal rows older than it. Relative order
# of every retained row is preserved, so the arrival-order contracts hold.

# Default: keep ~200 most-recent fully-resolved rows. Set to 0 to disable the
# count cap (age cap, if set, still applies).
_HISTORY_MAX_DEFAULT = 200
# Age cap (seconds) for terminal rows; default disabled (0/unset) so the
# count cap is the sole default mechanism and behaviour stays predictable.
_HISTORY_MAX_AGE_DEFAULT_S = 0.0


def _history_max() -> int:
    """Max number of most-recent *terminal* rows to retain. Read live from
    REACHY_NOTIFY_HISTORY_MAX so operators/tests can retune without a
    restart. Non-int / negative values fall back to the default; 0 disables
    the count cap."""
    raw = os.environ.get("REACHY_NOTIFY_HISTORY_MAX")
    if raw is None:
        return _HISTORY_MAX_DEFAULT
    try:
        n = int(raw)
    except (TypeError, ValueError):
        log.warning(
            "REACHY_NOTIFY_HISTORY_MAX=%r is not an int; using default %d",
            raw, _HISTORY_MAX_DEFAULT,
        )
        return _HISTORY_MAX_DEFAULT
    return n if n >= 0 else _HISTORY_MAX_DEFAULT


def _history_max_age_s() -> float:
    """Max age (seconds) of a retained terminal row. Read live from
    REACHY_NOTIFY_HISTORY_MAX_AGE_S. <=0 / unset / unparseable disables the
    age cap."""
    raw = os.environ.get("REACHY_NOTIFY_HISTORY_MAX_AGE_S")
    if raw is None:
        return _HISTORY_MAX_AGE_DEFAULT_S
    try:
        age = float(raw)
    except (TypeError, ValueError):
        return _HISTORY_MAX_AGE_DEFAULT_S
    return age if age > 0 else 0.0


def _is_terminal_row(d: dict) -> bool:
    """A row is fully resolved (reclaimable) once either:
    (a) it has been delivered AND acknowledged, OR
    (b) it is burned-in (hit the re-announce cap) AND delivered, AND its
        urgency is NOT critical.

    Rationale for (b): a burned-in row will never be surfaced by peek_* again
    (the `burnedin` flag gates it out), so it is effectively silent history.
    The file can grow without bound if burned-in non-critical rows are never
    reclaimed. CRITICAL rows (fire/CO/leak) are an exception: they must persist
    until the user explicitly ACKs them, even after the re-announce cap, because
    the consequences of silently discarding them are too severe."""
    if bool(d.get("delivered")) and bool(d.get("acknowledged")):
        return True
    if bool(d.get("burnedin")) and bool(d.get("delivered")):
        urgency = effective_urgency(
            (d.get("request") or {}).get("urgency"),
            (d.get("classified") or {}).get("urgency"),
        )
        if urgency != "critical":
            return True
    return False


def _is_narrator_history_row(d: dict) -> bool:
    """A WebUI ``POST /notify/narrator`` broadcast-history row — a DIFFERENT
    schema that shares the queue file: {ts,title,body,urgency,...,aphorism,
    desire_ids} with NO id/delivered/acknowledged. It is pure history (never a
    pending notification), so peek_* must skip it SILENTLY and compaction must
    bound it as its own class — it can never satisfy the delivered+acknowledged
    terminal predicate, so without this it accumulates without limit and spams a
    per-tick 'malformed row' warning (Wave-2 QA finding 2026-06-05)."""
    return (isinstance(d, dict) and "id" not in d
            and ("desire_ids" in d or "aphorism" in d))


def _terminal_row_age_s(d: dict, now: float) -> float | None:
    """Best-effort age of a terminal row, using the most specific timestamp
    available. Returns None if no usable timestamp is present (then the age
    cap cannot drop it — count cap still can)."""
    ts = d.get("acknowledged_at")
    if not isinstance(ts, (int, float)):
        ts = d.get("delivered_at")
    if not isinstance(ts, (int, float)):
        ts = d.get("received_at")
    if not isinstance(ts, (int, float)):
        return None
    return now - float(ts)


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

    @property
    def _flock_path(self) -> Path:
        """Sidecar lock file (M72 pattern, ported from DesiresQueue after the
        2026-06-10 M24 QA pass). Separate from the data file so the lock fd
        survives the data file's atomic replace in _rewrite()."""
        return self.path.with_suffix(self.path.suffix + ".lock")

    def _locked(self):
        """Cross-process + cross-thread exclusive section.

        The webui process (enqueue, /notify/ack, /notify/mark_delivered) and
        the subconscious process (the 10Hz drainer rewrite) share this JSONL.
        With only a threading.Lock, an append could land between the other
        process's read and truncating write and be silently overwritten — a
        fire alarm could vanish AFTER its POST /notify returned ok. flock on
        a sidecar serialises them; non-Linux degrades to thread-lock-only
        with a one-time warning (same contract as DesiresQueue).
        """
        from contextlib import contextmanager

        @contextmanager
        def _ctx():
            global _warned_no_fcntl
            with self._lock:
                if fcntl is None:  # pragma: no cover - non-Linux only
                    if not _warned_no_fcntl:
                        log.warning(
                            "fcntl unavailable; notification queue runs "
                            "WITHOUT cross-process locking (writes may be "
                            "lost under concurrency).")
                        _warned_no_fcntl = True
                    yield
                    return
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with open(self._flock_path, "a") as lock_fh:
                    fcntl.flock(lock_fh, fcntl.LOCK_EX)
                    try:
                        yield
                    finally:
                        fcntl.flock(lock_fh, fcntl.LOCK_UN)
        return _ctx()

    def enqueue(self, req: NotificationRequest, *,
                source: str | None = None) -> QueuedNotification:
        item = QueuedNotification(
            id=str(uuid4()),
            received_at=time.time(),
            request={**req.model_dump(), "source": source or req.source or "rest"},
        )
        with self._locked():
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
        with self._locked():
            for line in self.path.read_text().splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                if _is_narrator_history_row(d):
                    continue  # narrator broadcast history, not a pending notification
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
        with self._locked():
            lines = self.path.read_text().splitlines()
            rewritten: list[str] = []
            # Parallel to `rewritten`: the parsed dict for each emitted line,
            # or None for a line we could not parse (passed through verbatim).
            # Used by _compact_terminal() to reclaim fully-resolved history
            # without disturbing pending / unparseable rows.
            parsed: list[dict | None] = []
            for line in lines:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    rewritten.append(line)
                    parsed.append(None)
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
                            urgency = effective_urgency(
                                (d.get("request") or {}).get("urgency"),
                                (d.get("classified") or {}).get("urgency"))
                            # Auto-ACK low/medium; high/critical needs explicit ACK
                            if urgency in ("low", "medium"):
                                d["acknowledged"] = True
                                d["acknowledged_at"] = d["delivered_at"]
                            # M21 fix — first delivery may already hit the cap
                            # if MAX_REANNOUNCE_COUNT is set to 1. `critical`
                            # gets a far more generous bound (a high finite play
                            # cap OR a wall-clock TTL) instead of the old
                            # never-burns-in exemption, so an unACK'd emergency
                            # nags hard but cannot repeat for days / across every
                            # reboot. See models.reannounce_exhausted.
                            if reannounce_exhausted(urgency, d["announce_count"],
                                                    d.get("received_at"), d["delivered_at"]):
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
                            urgency = effective_urgency(
                                (d.get("request") or {}).get("urgency"),
                                (d.get("classified") or {}).get("urgency"))
                            # `critical` keeps nagging until ACK, but bounded:
                            # it burns in once it exhausts the generous critical
                            # play cap / TTL (models.reannounce_exhausted), so a
                            # never-ACK'd emergency stops auto-re-firing instead
                            # of replaying every 9 min forever (and on each boot).
                            if reannounce_exhausted(urgency, d["announce_count"],
                                                    d.get("received_at"), d["delivered_at"]):
                                d["burnedin"] = True
                            changed = True
                        # else: delivered + already acked → no-op (idempotent).
                    if acknowledged and not d.get("acknowledged"):
                        d["acknowledged"] = True
                        d["acknowledged_at"] = time.time()
                        changed = True
                rewritten.append(json.dumps(d))
                parsed.append(d)
            # M24 (bug 11): reclaim fully-resolved history so the file cannot
            # grow without bound (and the O(n)-per-tick drain stays bounded).
            rewritten = self._compact_terminal(rewritten, parsed)
            # Atomic replace: a reader in the other process must never see
            # a truncated/partial file (write_text truncates in place).
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            with open(tmp, "w", encoding="utf-8") as _f:
                _f.write("\n".join(rewritten) + "\n")
                _f.flush()
                os.fsync(_f.fileno())
            os.replace(tmp, self.path)
        return changed

    def _compact_terminal(self, rewritten: list[str],
                          parsed: "list[dict | None]") -> list[str]:
        """Drop the oldest *fully-resolved* rows beyond the retention policy.

        `rewritten[i]` is the serialized JSON line and `parsed[i]` is its
        parsed dict (or None for an unparseable line we pass through verbatim).
        The two lists are positionally aligned and in file/arrival order.

        Retention: keep at most `_history_max()` most-recent terminal rows
        (by file order) and, if an age cap is configured, additionally drop
        terminal rows older than it. NON-terminal rows (pending, or delivered-
        but-unacked — including burned-in-but-unacked) and unparseable rows are
        ALWAYS retained, so no peek_* path loses a row it still needs and the
        relative order of every retained row is preserved.

        Called under `self._lock`.
        """
        cap = _history_max()
        max_age = _history_max_age_s()
        # cap<=0 disables the count cap; with no age cap there is nothing to do.
        if cap <= 0 and max_age <= 0:
            return rewritten

        drop: set[int] = set()

        # --- terminal notification rows (delivered AND acknowledged) ---
        # Indices in file order (oldest first).
        terminal_idx = [
            i for i, d in enumerate(parsed)
            if d is not None and _is_terminal_row(d)
        ]
        # Count cap: drop all but the most-recent `cap` terminal rows.
        if cap > 0 and len(terminal_idx) > cap:
            drop.update(terminal_idx[:len(terminal_idx) - cap])
        # Age cap: drop terminal rows older than max_age (best-effort ts).
        if max_age > 0:
            now = time.time()
            for i in terminal_idx:
                age = _terminal_row_age_s(parsed[i], now)  # type: ignore[arg-type]
                if age is not None and age > max_age:
                    drop.add(i)

        # --- narrator-history rows (POST /notify/narrator) ---
        # They share this file but can NEVER become terminal (no id/delivered/
        # acknowledged), so the terminal path above cannot reclaim them. Bound
        # them as their own class under the same count cap: keep the most-recent
        # `cap` by file order, drop the rest (Wave-2 QA finding 2026-06-05).
        if cap > 0:
            narrator_idx = [
                i for i, d in enumerate(parsed)
                if d is not None and _is_narrator_history_row(d)
            ]
            if len(narrator_idx) > cap:
                drop.update(narrator_idx[:len(narrator_idx) - cap])

        if not drop:
            return rewritten

        kept = [s for i, s in enumerate(rewritten) if i not in drop]
        log.info(
            "notifications compaction: pruned %d fully-resolved row(s) "
            "(kept %d of %d; cap=%d age_s=%.0f)",
            len(drop), len(kept), len(rewritten), cap, max_age,
        )
        return kept

    def set_classified(self, notification_id: str, classified: dict) -> bool:
        """M24 QA 2026-06-10 (finding 5) — persist the announce-time
        classification onto the queued row so the urgency lifecycle
        (mark_delivered auto-ACK/burn-in, peek_due_for_announce re-announce,
        the quiet-mode critical bypass) keys off it instead of only the raw
        request urgency. Idempotent; returns True when the row changed."""
        if not self.path.exists():
            return False
        changed = False
        with self._locked():
            rewritten: list[str] = []
            for line in self.path.read_text().splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    rewritten.append(line)
                    continue
                if d.get("id") == notification_id \
                        and d.get("classified") != classified:
                    d["classified"] = classified
                    changed = True
                rewritten.append(json.dumps(d))
            if changed:
                # Same atomic-replace contract as mark_delivered — a reader
                # in the other process must never see a partial file.
                tmp = self.path.with_suffix(self.path.suffix + ".tmp")
                with open(tmp, "w", encoding="utf-8") as _f:
                    _f.write("\n".join(rewritten) + "\n")
                    _f.flush()
                    os.fsync(_f.fileno())
                os.replace(tmp, self.path)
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
        with self._locked():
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
                urgency = effective_urgency(
                                (d.get("request") or {}).get("urgency"),
                                (d.get("classified") or {}).get("urgency"))
                if urgency not in ("high", "critical"):
                    continue
                filtered = {k: d[k] for k in known if k in d}
                if all(k in filtered for k in ("id", "received_at", "request")):
                    try:
                        urgent_unacked.append(QueuedNotification(**filtered))
                    except Exception:
                        continue
        # Dedup by id: a HIGH notification can be delivered between the two
        # locked reads (peek_undelivered then urgent_unacked), appearing in both.
        # Prefer the urgent_unacked version (has delivered=True) by building a
        # dict that lets it overwrite the pending version.
        seen: dict[str, QueuedNotification] = {}
        for it in all_items + urgent_unacked:
            seen[it.id] = it
        return [it for it in seen.values() if it.id not in snoozed]

    def stats(self) -> dict:
        if not self.path.exists():
            return {"total": 0, "pending": 0, "delivered": 0}
        total = pending = delivered = 0
        with self._locked():
            for line in self.path.read_text().splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                # M24 QA 2026-06-10 (finding 6): narrator broadcast-history
                # rows share this file but are never pending notifications —
                # peek_* already skip them; stats must too or POST /notify's
                # `pending` field inflates by up to 200 retained rows.
                if _is_narrator_history_row(d):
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
            from .mqtt import MQTTNotificationQueue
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
