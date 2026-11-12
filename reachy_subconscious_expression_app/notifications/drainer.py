"""M20.6 — last-mile drainer: notifications → desires queue, plus the
desire builders (single-notification + batch-summary).

Split out of the M20 god-module (M52 refactor) — PURE re-org, no behaviour
change.

The notification queue (JSONL or MQTT) accumulates. The desires queue is
what the subconscious motor loop actually pulls. Without a bridge,
notifications never reach the robot's body. This drainer runs once per
subconscious tick, picks at most one pending notification, classifies it,
and enqueues a MotionDesire.

Safety properties (see DESIGN's "Notification → desire path"):
  1. Singleton enforcement is delegated to M1.7 motor_lock — only one
     subconscious process owns the motors, so only one drainer is ever
     running. No new mutex/thread.
  2. Rate cap (`max_per_tick`, default 1): even if 100 notifications are
     pending, only one becomes a desire per tick. The motor pipeline gets
     a smooth trickle, not a flood.
  3. Coalesce window (default 60s): identical (source, message) pairs
     fired in quick succession collapse to a single utterance. The
     duplicates are mark_delivered'd so they drain out without firing.
  4. Backpressure (default 5): if the desires queue is already deep,
     skip this tick entirely. Lets the motors catch up.

Intent mapping (NotifyIntent → MotionDesire Intent):
  - alert / question → "alert" (high arousal, attention-grabbing)
  - celebrate        → "amused"
  - inform / reminder/ status → "curious" (calm engagement)
Prosody is passthrough — both schemas share the same Literal set.

The three LLM-backed helpers (`classify_notification`,
`summarise_batch_with_llm`, `interpret_notification_with_llm`) are resolved
through the package object at call time so the existing tests that
`monkeypatch.setattr(notif_mod, "classify_notification", ...)` (etc.) keep
working unchanged.
"""

from __future__ import annotations

import time

from .coalesce import (
    CONTENT_HASH_OBSERVE_WINDOW_S,
    _CONTENT_HASH_STATE,
    _content_hash,
    _hash_key,
    _normalize_message,
    _normalize_source,
    _save_persisted_coalesce,
    _should_log_coalesce_skip,
)
from .intros import (
    _build_content_primitive_sequence,
    _intro_label,
    _pick_intro_primitive,
    _resolve_intro_flag,
    _validate_piper_voice,
)
from .models import (
    MoodCategory,
    NotificationClassification,
    NotificationRequest,
    _mood_for_intent,
    _next_reannounce_delay,
    effective_urgency,
    log,
)
from .quiet import (
    _is_critical,
    clear_quiet_mode,
    quiet_mode_active,
    quiet_mode_until,
    set_quiet_window,
)
from .silent import (
    append_pre_prompt_entry,
    fallback_classification,
    is_urgent,
    primitive_for_silent_signal,
    should_signal_silently,
)
from .quiet import DEFAULT_QUIET_WINDOW_S


def _pkg():
    """Lazy package handle so monkeypatches that target
    `notifications.classify_notification` / `.summarise_batch_with_llm` /
    `.interpret_notification_with_llm` / `._DEFAULT_QUEUE` / `._COALESCE_STATE`
    are honoured at call time."""
    import reachy_subconscious_expression_app.notifications as _n
    return _n


_NOTIFY_TO_DESIRE_INTENT = {
    "alert":     "alert",
    "question":  "alert",
    "celebrate": "amused",
    "inform":    "curious",
    "reminder":  "curious",
    "status":    "calm",
}


def _record_mood_announce() -> None:
    """M27 — an announce reaching the body nudges the live mood (milestone/
    notification delivered). Best-effort bookkeeping, same contract as the
    activity diary: a mood failure must never break the drain loop."""
    try:
        from ..expression.mood_state import record_event
        record_event("milestone_done")
    except Exception:
        log.debug("drainer: mood record_event failed (non-fatal)", exc_info=True)


def drain_notifications_to_desires(
    *,
    notif_queue=None,            # NotificationQueue | MQTTNotificationQueue | None
    desires_queue=None,          # DesiresQueue | None
    max_per_tick: int = 1,
    coalesce_window_s: float = 60.0,
    backpressure_threshold: int = 5,
    coalesce_state: dict | None = None,
) -> dict:
    """Pull at most `max_per_tick` pending notifications, classify each,
    enqueue MotionDesire(s) onto `desires_queue`.

    Returns a counters dict — fully introspectable, no side channels:
      {drained, skipped_coalesced, skipped_backpressure, errors}

    Called from the subconscious main loop BEFORE the desires drain so
    notifications become desires immediately. Failure is non-fatal: the
    caller catches exceptions and continues; we additionally track per-item
    failures in the `errors` counter so the loop keeps making progress.

    No singleton/mutex of our own: the subconscious motor_lock (M1.7) already
    guarantees one drainer process per machine. No new threads here.

    **Rate cap (M20.7):** `max_per_tick` is a cap on **notifications**
    processed per tick, NOT desires. A single remote notification with the
    two-step delivery enabled produces two desires (espeak intro + piper
    content) and still counts as one toward the cap. This is intentional —
    the cap exists to throttle inbound HA-volume events, not to throttle the
    motor pipeline itself (which serializes desires naturally).
    """
    from ..core.queue import DesiresQueue
    from ..core.schema import MotionDesire, MotionDesireContext

    n = _pkg()
    notif_q = notif_queue if notif_queue is not None else n.default_queue()
    des_q = desires_queue if desires_queue is not None else DesiresQueue()
    state = coalesce_state if coalesce_state is not None else n._COALESCE_STATE

    out = {
        "drained": 0,
        "skipped_coalesced": 0,
        "skipped_backpressure": 0,
        "errors": 0,
    }

    # Notification-expression toggle (notifications.notify_expression): ON by
    # default. When OFF, a notification's body gesture is dropped so it is
    # speech-only. No motor-busy probe — the desires queue + single motor owner
    # (M1.7) already serialize gestures, and guard mode already runs the
    # executor tts_only, so a notification never fights for the motors.
    from . import notify_expression
    _suppress = not notify_expression.enabled()

    def _suppress_gesture() -> bool:
        return _suppress

    # Backpressure check: if the motor pipeline is already deep, skip this tick.
    try:
        depth = des_q.depth()
    except Exception:
        log.exception("drainer: desires_queue.depth() failed; assuming 0")
        depth = 0
    # Backpressure must NOT block CRITICAL items — a critical is an emergency
    # that must reach the human immediately (the same invariant the quiet gate
    # honours). When the pipeline is deep we therefore drain ONLY criticals (via
    # the criticals-only branch below) and HOLD non-criticals — rather than
    # returning outright, which silently delayed a fire/CO/leak alarm behind a
    # motor backlog.
    backpressured = depth >= backpressure_threshold
    if backpressured:
        out["skipped_backpressure"] = 1
        log.info("drainer: desires depth=%d >= %d — draining criticals only "
                 "this tick", depth, backpressure_threshold)

    try:
        pending = notif_q.peek_due_for_announce()
    except Exception:
        log.exception("drainer: peek_due_for_announce failed")
        out["errors"] += 1
        return out

    if not pending:
        return out

    now = time.time()

    # ---- M20.8 — quiet-mode gate -----------------------------------------
    # If quiet is active: drain ONLY critical items (rate cap bypassed for
    # safety). Non-critical items remain queued for the eventual batch
    # summary. If no critical items, return zeros — do NOT mark anything
    # delivered.
    if quiet_mode_active(now) or backpressured:
        # M24 QA 2026-06-10 (finding 5): the bypass predicate must see the
        # announce-time classification, not just the raw request urgency —
        # a request sent WITHOUT explicit urgency used to sit invisible to
        # this gate until quiet expired, however critical its content.
        # Rows lacking both an explicit urgency and a persisted
        # classification are classified ONCE here and the result persisted
        # on the row, bounding the LLM cost at one call per notification.
        critical_items: list[tuple] = []   # (queued, req, classified|None)
        for q_row in pending:
            try:
                r = NotificationRequest.model_validate(q_row.request)
            except Exception:
                log.exception("drainer: skipping malformed notification "
                              "id=%s (quiet gate)", getattr(q_row, "id", "?"))
                out["errors"] += 1
                continue
            cls = None
            if getattr(q_row, "classified", None):
                try:
                    cls = NotificationClassification.model_validate(
                        q_row.classified)
                except Exception:
                    cls = None
            if cls is None and r.urgency is None:
                try:
                    pre = (r.data or {}).get("classified") if r.data else None
                    if pre and isinstance(pre, dict):
                        cls = NotificationClassification.model_validate(pre)
                    else:
                        cls = n.classify_notification(r)
                except Exception:
                    log.exception("drainer: classify failed (quiet gate)")
                    cls = None
                if cls is None:
                    cls = fallback_classification(r)
                try:
                    notif_q.set_classified(q_row.id, cls.model_dump())
                except Exception:
                    log.exception("drainer: persist classification failed "
                                  "(quiet gate)")
            if _is_critical(r, cls):
                critical_items.append((q_row, r, cls))
        if not critical_items:
            log.info("drainer: no critical items to drain (quiet=%s backpressure=%s) "
                     "— holding %d non-critical queued",
                     quiet_mode_active(now), backpressured, len(pending))
            return out
        # Drain ONLY the critical items, bypassing max_per_tick.
        for queued, req, classified in critical_items:
            if classified is None:
                # Explicit-critical row not yet classified (the gate only
                # auto-classifies urgency-less rows) — resolve + persist.
                try:
                    pre = (req.data or {}).get("classified") if req.data else None
                    if pre and isinstance(pre, dict):
                        classified = NotificationClassification.model_validate(pre)
                    else:
                        classified = n.classify_notification(req)
                except Exception:
                    log.exception("drainer: classify failed (quiet+critical)")
                    classified = None
                if classified is None:
                    classified = fallback_classification(req)
                try:
                    notif_q.set_classified(queued.id, classified.model_dump())
                except Exception:
                    log.exception("drainer: persist classification failed "
                                  "(quiet+critical)")
            # M24 QA 2026-06-10 (finding 4): the bypass must honour the same
            # coalesce window as the normal path — a flood of N identical
            # criticals during quiet hours used to play N times in ONE tick
            # (quiet mode amplifying exactly the duplicate burst the 60s
            # window exists to collapse). Duplicates inside the window are
            # marked delivered+acked like the normal skip branch would.
            # M24 QA 2026-06-10 (obs 4a): re-fires of the SAME still-unacked
            # critical follow the M21 60→180→540s backoff, mirroring the
            # normal path — without this, dropping the auto-ACK below would
            # re-fire the alarm every flat 60s window all night.
            key = _hash_key(req)
            last = state.get(key)
            effective_window = coalesce_window_s
            try:
                ac = int(getattr(queued, "announce_count", 0) or 0)
            except Exception:
                ac = 0
            if ac > 0:
                effective_window = max(coalesce_window_s,
                                       _next_reannounce_delay(ac))
            if last is not None and (now - last) < effective_window:
                out["skipped_coalesced"] += 1
                if not queued.delivered:
                    try:
                        notif_q.mark_delivered(queued.id)
                        notif_q.mark_acknowledged(queued.id)
                    except Exception:
                        log.exception(
                            "drainer: mark duplicate critical failed")
                        out["errors"] += 1
                    log.info("drainer: quiet-mode critical duplicate "
                             "coalesced (source=%s msg=%r)",
                             req.source, req.message[:40])
                continue
            try:
                built = _build_desire_from_notification(
                    req, classified, suppress_gesture=_suppress_gesture())
            except Exception:
                log.exception("drainer: build critical desire failed")
                out["errors"] += 1
                continue
            from ..core.schema import MotionDesire as _MD
            desires_to_push = [built] if isinstance(built, _MD) else list(built)
            enqueue_failed = False
            for d in desires_to_push:
                try:
                    des_q.enqueue(d)
                except Exception:
                    log.exception("drainer: enqueue critical failed")
                    out["errors"] += 1
                    enqueue_failed = True
                    break
            if enqueue_failed:
                continue
            # M24 QA 2026-06-10 (obs 4a) design call: NO auto-ACK. The old
            # mark_acknowledged here meant a critical played ONCE during
            # quiet hours and went silent — inverting the "critical must
            # nag until explicit ACK" carve-out exactly when the user is
            # asleep (and, with M58 night-volume, at the dimmed level).
            # Delivered-but-unacked criticals re-surface via
            # peek_due_for_announce and re-fire on the backoff schedule
            # above until explicitly ACKed.
            try:
                notif_q.mark_delivered(queued.id)
            except Exception:
                log.exception("drainer: mark critical delivered failed")
                out["errors"] += 1
            state[key] = now
            try:
                _save_persisted_coalesce(state)
            except Exception:
                log.debug("drainer: persist coalesce failed", exc_info=True)
            out["drained"] += 1
            _record_mood_announce()
            log.info("drainer: quiet-mode CRITICAL bypass drained id=%s",
                     queued.id[:8] if isinstance(queued.id, str) else queued.id)
        return out

    # ---- M20.8 — quiet just expired: batch-summary path ------------------
    # If a quiet file existed and is now past expiry, AND there are 2+
    # non-critical pending items, build a single summary desire instead of
    # the usual per-tick drain. Critical items are excluded from the batch
    # — they're already loud and immediate by definition.
    quiet_until = quiet_mode_until()
    if quiet_until is not None and quiet_until <= now:
        non_critical_pending = []
        for q in pending:
            try:
                r = NotificationRequest.model_validate(q.request)
            except Exception:
                continue
            # Classification-aware (like the quiet gate): a row with no explicit
            # urgency but a persisted classified.urgency == critical must NOT be
            # swept into the batch summary + force-acked — that would silence an
            # unacknowledged emergency by demoting it into a digest.
            cls = None
            if getattr(q, "classified", None):
                try:
                    cls = NotificationClassification.model_validate(q.classified)
                except Exception:
                    cls = None
            if not _is_critical(r, cls):
                non_critical_pending.append((q, r))
        if len(non_critical_pending) >= 2:
            try:
                summary_desire = _build_batch_summary_desire(non_critical_pending)
            except Exception:
                log.exception("drainer: building batch summary failed")
                out["errors"] += 1
                # Fall through to normal path so progress is still made.
            else:
                try:
                    des_q.enqueue(summary_desire)
                except Exception:
                    log.exception("drainer: enqueue batch summary failed")
                    out["errors"] += 1
                    return out
                for queued, _r in non_critical_pending:
                    try:
                        notif_q.mark_delivered(queued.id)
                        notif_q.mark_acknowledged(queued.id)
                    except Exception:
                        log.exception(
                            "drainer: mark batch item delivered failed id=%s",
                            queued.id,
                        )
                        out["errors"] += 1
                # Open a fresh quiet window so subsequent low/medium
                # notifications keep batching for another 30 min.
                try:
                    set_quiet_window(DEFAULT_QUIET_WINDOW_S)
                except Exception:
                    log.exception("drainer: set_quiet_window after batch failed")
                    out["errors"] += 1
                out["drained"] = len(non_critical_pending)
                log.info("drainer: batched %d notifications into one summary "
                         "desire; fresh quiet window opened",
                         len(non_critical_pending))
                return out
        # 0 or 1 non-critical → clear the expired file and fall through to
        # normal drain. Don't leave a stale file lying around.
        try:
            clear_quiet_mode()
        except Exception:
            log.exception("drainer: clear_quiet_mode after expiry failed")

    processed = 0

    for queued in pending:
        if processed >= max_per_tick:
            break

        try:
            req = NotificationRequest.model_validate(queued.request)
        except Exception:
            log.exception("drainer: skipping malformed notification id=%s",
                          getattr(queued, "id", "?"))
            out["errors"] += 1
            continue

        key = _hash_key(req)
        last = state.get(key)
        # M21 fix — exponential backoff for RE-fires of the same id.
        # Previously a fixed 60s window applied uniformly. Now we use
        # max(coalesce_window_s, _next_reannounce_delay(announce_count))
        # so re-fires get spaced out 60→180→540s while first-time same-
        # content-from-different-id still collapses on the 60s window.
        effective_window = coalesce_window_s
        try:
            ac = int(getattr(queued, "announce_count", 0) or 0)
        except Exception:
            ac = 0
        if ac > 0:
            effective_window = max(coalesce_window_s,
                                   _next_reannounce_delay(ac))
        if last is not None and (now - last) < effective_window:
            out["skipped_coalesced"] += 1
            should_log, total_in_window = _should_log_coalesce_skip(key, now=now)
            log_fn = log.info if should_log else log.debug
            log_fn(
                "drainer: coalescing duplicate (source=%s msg=%r); "
                "last fired %.1fs ago — skipping + marking delivered "
                "[count_in_window=%d window=%.0fs]",
                req.source, req.message[:40], now - last,
                total_in_window, effective_window,
            )
            # M24 QA 2026-06-10 (finding 1): only mark TRUE duplicates
            # (a new id never yet delivered) — collapsing them is the
            # dedupe working. An already-delivered unacked row re-surfaced
            # by peek_due_for_announce lands here on every 0.1s tick while
            # inside its backoff window; mark_delivered on that SAME id
            # bumps announce_count (nqueue's not-was-acked branch), so the
            # 3-play cap burned in ~0.3s after the FIRST play and the
            # M21 60→180→540s re-announce schedule never fired. The count
            # must only ever move when a desire is actually enqueued.
            if not queued.delivered:
                try:
                    notif_q.mark_delivered(queued.id)
                except Exception:
                    log.exception("drainer: mark_delivered (coalesce) failed")
                    out["errors"] += 1
            try:
                _save_persisted_coalesce(state)
            except Exception:
                log.debug("drainer: persist coalesce failed", exc_info=True)
            continue

        # M21 fix — content-hash observability (NEW, in addition to
        # source+message). For long messages (>500 chars) the (source,
        # message) tuple is brittle; the SHA-256 of normalized content
        # gives a *second* defense that ALSO crosses sources. We never
        # block on this — it's a WARN log so an operator can spot
        # "same news from two HA sensors" while debugging.
        try:
            chash = _content_hash(_normalize_source(req.source),
                                  _normalize_message(req.message))
            prev_hash = _CONTENT_HASH_STATE.get(chash)
            if prev_hash is not None:
                prev_ts, prev_id = prev_hash
                if (now - prev_ts) <= CONTENT_HASH_OBSERVE_WINDOW_S \
                        and prev_id != queued.id:
                    log.warning(
                        "drainer: content-hash near-dupe observed "
                        "(hash=%s prev_id=%s this_id=%s gap=%.0fs); "
                        "not blocking — both will be processed",
                        chash, prev_id[:8] if isinstance(prev_id, str) else prev_id,
                        queued.id[:8] if isinstance(queued.id, str) else queued.id,
                        now - prev_ts,
                    )
            # Bounded growth: this observability-only map otherwise never
            # evicts. Sweep entries older than the window once it grows past a
            # cap (common path stays O(1); never gates delivery).
            if len(_CONTENT_HASH_STATE) > 256:
                for _ch in [_ch for _ch, (_cts, _cid)
                            in list(_CONTENT_HASH_STATE.items())
                            if (now - _cts) > CONTENT_HASH_OBSERVE_WINDOW_S]:
                    _CONTENT_HASH_STATE.pop(_ch, None)
            _CONTENT_HASH_STATE[chash] = (now, queued.id)
        except Exception:
            log.debug("drainer: content-hash observe failed", exc_info=True)

        # Classify (LLM, with fallback). M24 QA 2026-06-10 (finding 5) —
        # a classification persisted on the row at a previous announce is
        # reused, so re-fires don't re-pay the LLM call and the lifecycle
        # stays consistent across fires; a fresh result is persisted so the
        # ACK lifecycle (mark_delivered / peek_due_for_announce) keys off it.
        classified = None
        if getattr(queued, "classified", None):
            try:
                classified = NotificationClassification.model_validate(
                    queued.classified)
            except Exception:
                classified = None
        if classified is None:
            try:
                # Honor a pre-classified payload in data.classified — avoids the LLM
                # call entirely when an upstream HA automation has done it for us.
                pre = (req.data or {}).get("classified") if req.data else None
                if pre and isinstance(pre, dict):
                    classified = NotificationClassification.model_validate(pre)
                else:
                    classified = n.classify_notification(req)
            except Exception:
                log.exception("drainer: classify_notification raised")
                classified = None

            if classified is None:
                classified = fallback_classification(req)
            try:
                notif_q.set_classified(queued.id, classified.model_dump())
            except Exception:
                log.debug("drainer: persist classification failed",
                          exc_info=True)

        # Build the desire(s). M20.7 — one notification may now yield TWO
        # desires (espeak intro + piper content). The rate cap below still
        # treats this as a single notification-unit; the desires queue
        # naturally serializes them.
        try:
            built = _build_desire_from_notification(
                req, classified, suppress_gesture=_suppress_gesture())
        except Exception:
            log.exception("drainer: building MotionDesire failed for id=%s",
                          queued.id)
            out["errors"] += 1
            continue
        # Backwards compat: support single-desire returns from tests/legacy.
        from ..core.schema import MotionDesire as _MD
        if isinstance(built, _MD):
            desires_to_push = [built]
        else:
            desires_to_push = list(built)

        # Silent path: also append to pre-prompt so the next conv-thread
        # leads with the pending message.
        if should_signal_silently(req, classified):
            try:
                append_pre_prompt_entry(req, classified)
            except Exception:
                log.exception("drainer: append_pre_prompt_entry failed")
                # Non-fatal; continue with the silent desire enqueue.

        # Enqueue the desire(s) in order.
        enqueue_failed = False
        for d in desires_to_push:
            try:
                des_q.enqueue(d)
            except Exception:
                log.exception("drainer: enqueue desire failed id=%s", queued.id)
                out["errors"] += 1
                enqueue_failed = True
                break
        if enqueue_failed:
            continue

        # Mark delivered. For low/medium, this auto-ACKs (clears from
        # peek_due_for_announce). For high/critical, the notification stays
        # in the "delivered-but-unacked" set for re-announce until the
        # explicit ACK fires — the subconscious will only re-announce on
        # IDLE ticks (separate path, M21).
        try:
            notif_q.mark_delivered(queued.id)
        except Exception:
            log.exception("drainer: mark_delivered failed id=%s", queued.id)
            out["errors"] += 1
            # Still count as drained — the desire is queued.

        state[key] = now
        try:
            _save_persisted_coalesce(state)
        except Exception:
            log.debug("drainer: persist coalesce failed", exc_info=True)
        out["drained"] += 1
        processed += 1
        _record_mood_announce()
        log.info("drainer: enqueued desire for notification id=%s "
                 "urgency=%s intent=%s silent=%s",
                 queued.id[:8] if isinstance(queued.id, str) else queued.id,
                 classified.urgency, classified.intent,
                 should_signal_silently(req, classified))

    return out


DEFAULT_CONTENT_ENGINE: str | None = None

# Maximum number of notifications mentioned by name in a batch-summary
# announcement; the rest are summarized as "… and N more.".
BATCH_SUMMARY_MAX_ITEMS = 5


# M20.11.3 — urgency-rank used to pick the dominant urgency from a batch.
_URGENCY_RANK: dict[str, int] = {
    "low": 0, "medium": 1, "high": 2, "critical": 3,
}

# Urgency → mood-category for the batch-summary content gesture. Critical
# would mean the batch fired during quiet-mode (rare — criticals normally
# bypass quiet), but we keep it complete + safe.
BATCH_URGENCY_TO_MOOD: dict[str, MoodCategory] = {
    "low":      "calm",
    "medium":   "curious",      # tracker: matches "thoughtful pool" via curious
    "high":     "curious",
    "critical": "fearful",
}


def _dominant_urgency(items: list) -> str:
    """Return the highest urgency string across `items` (list of
    `(QueuedNotification, NotificationRequest)` tuples).

    Items without an explicit urgency default to "medium" (matches the
    schema's implicit fallback). Empty list → "medium".
    """
    if not items:
        return "medium"
    best = None
    best_rank = -1
    for q_item, req in items:
        raw_cls = getattr(q_item, "classified", None)
        cls_d = raw_cls if isinstance(raw_cls, dict) else None
        urgency = effective_urgency(req.urgency, (cls_d or {}).get("urgency"))
        rank = _URGENCY_RANK.get(urgency, 1)
        if rank > best_rank:
            best = urgency
            best_rank = rank
    return best or "medium"


def _build_batch_summary_desire(items: list):
    """M20.8 — build ONE MotionDesire summarizing a list of non-critical
    notifications. `items` is a list of `(QueuedNotification, NotificationRequest)`
    tuples in arrival order.

    Format:
      announce_text = "You have N notifications: from L1: m1; from L2: m2; …."
      capped at BATCH_SUMMARY_MAX_ITEMS named items, with a tail clause
      "… and M more." when truncated.

    intent=alert, prosody=warm, intensity=0.5. M20.11.3 — primitive is now
    chosen by the batch's dominant urgency (critical→fearful, high→curious,
    medium→curious, low→calm) via `primitives_for(category)`. Falls back
    to `thoughtful1` if the category has no live primitives.
    """
    from ..expression.primitives import default_registry
    from ..expression.primitive_tags import primitives_for
    from ..core.schema import MotionDesire, MotionDesireContext

    n = len(items)
    head = items[:BATCH_SUMMARY_MAX_ITEMS]
    short_summaries: list[str] = []
    for _q, req in head:
        label = _intro_label(req)
        msg = (req.message or "").strip()
        short_summaries.append(f"from {label}: {msg[:60]}")

    body = "; ".join(short_summaries)
    if n > BATCH_SUMMARY_MAX_ITEMS:
        extra = n - BATCH_SUMMARY_MAX_ITEMS
        announce_text = (
            f"You have {n} notifications: {body}… and {extra} more."
        )
    else:
        announce_text = f"You have {n} notifications: {body}."

    # M20.9 — when the LLM-summariser toggle is ON (default), try to replace
    # the rule-based concatenation with a natural-sounding sentence. Any
    # failure (no HF token, network error, validation) silently falls back
    # to the rule-based string we already built above.
    if _pkg().batch_summary_llm_active():
        try:
            queued_only = [q for q, _r in items]
            llm_text = _pkg().summarise_batch_with_llm(queued_only)
        except Exception:
            log.exception("batch summary: summarise_batch_with_llm raised")
            llm_text = None
        if llm_text:
            announce_text = llm_text
        else:
            log.warning(
                "batch summary: LLM summariser returned None — "
                "falling back to rule-based concatenation",
            )

    # M20.11.3 — content-typed gesture for the batch.
    reg = default_registry()
    urgency = _dominant_urgency(items)
    category = BATCH_URGENCY_TO_MOOD.get(urgency, "curious")
    pool = [p for p in primitives_for(category) if p in reg.all()]
    if pool:
        # M66 — recency-weighted draw (was the deterministic pool[0],
        # which looped the same gesture for every batch of one urgency).
        from ..expression.recency import weighted_pick
        prim = weighted_pick(pool) or pool[0]
    else:
        prim = "thoughtful1" if "thoughtful1" in reg.all() else None

    return MotionDesire(
        source="reaction",
        intent="alert",
        prosody="warm",
        primitives=[prim] if prim else [],
        intensity=0.5,
        duration_hint_s=3.0,
        interruptible=True,
        announce_text=announce_text,
        announce_engine=DEFAULT_CONTENT_ENGINE,
        announce_voice=None,
        context=MotionDesireContext(
            last_user_utterance=None,
            tool_call_id="notify:batch-summary",
        ),
    )


def _build_desire_from_notification(req: NotificationRequest,
                                    classified: NotificationClassification,
                                    *, suppress_gesture: bool = False):
    """Construct one or two MotionDesires from a classified notification.

    ``suppress_gesture`` (the motor-gate, see ``notifications.motor_gate``):
    when True the body/intro primitives are dropped so the notification is
    speech-only and never competes for the motors. A silent (gesture-only)
    notification then yields no content desire at all — its content is still
    stored for the next conversation by the caller's pre-prompt append.

    Returns a list of MotionDesires in playback order:

      - **Intro desire** (optional, M20.7): a short espeak "Message from
        <label>." line that plays *first*. Emitted when the resolved
        `intro` flag is True (see `_resolve_intro_flag`). Not interruptible
        so it can't be cut off before the content begins.
      - **Content desire**: the actual announcement. Same shape as
        pre-M20.7 — high/critical → loud (`announce_text` set,
        high-arousal primitive, piper); low/medium → silent
        (no `announce_text`, soft emotion primitive).

    Caller (the drainer) pushes both onto the desires queue in order.
    Rate cap is applied at the **notification** layer, not the desire
    layer — one notification still equals one rate-cap unit regardless
    of whether it yields 1 or 2 desires.
    """
    from ..expression.primitives import default_registry
    from ..expression.primitive_tags import primitives_for
    from ..core.schema import MotionDesire, MotionDesireContext

    n = _pkg()
    silent = should_signal_silently(req, classified)
    urgent = (not silent) and is_urgent(req, classified)
    desire_intent = _NOTIFY_TO_DESIRE_INTENT.get(classified.intent, "alert")
    want_intro = _resolve_intro_flag(req)
    tool_call_id = f"notify:{req.source or 'unknown'}"

    desires: list = []

    if want_intro:
        intro_line = req.intro_text or f"Message from {_intro_label(req)}."
        # M20.10 — pick the attention primitive from the per-source pool
        # (or the random / fixed mode per the toggle). `_pick_intro_primitive`
        # validates names against the live registry so we never enqueue a
        # missing primitive.
        reg = default_registry()
        intro_prim = None if suppress_gesture else _pick_intro_primitive(req, reg)
        intro_desire = MotionDesire(
            source="reaction",
            intent="acknowledge",
            prosody="terse",
            primitives=[intro_prim] if intro_prim else [],
            intensity=0.3,
            duration_hint_s=1.5,
            # The intro must not be preempted, otherwise the user would
            # hear "Message fr—" cut off before the content begins.
            interruptible=False,
            announce_text=intro_line,
            announce_engine="espeak",
            announce_voice=None,
            urgent_broadcast=urgent,
            context=MotionDesireContext(
                last_user_utterance=None,
                tool_call_id=f"{tool_call_id}:intro",
            ),
        )
        desires.append(intro_desire)

    # Primitive selection for the content desire.
    if silent:
        prim = primitive_for_silent_signal(req, classified)
        # Silent signals are short, single-gesture acknowledgements — they
        # don't carry a long TTS clip, so the M20.13 multi-stage sequence
        # would be both pointless and visually busy. Keep them single-prim.
        primitives = [prim] if prim else []
        announce_text = None
        intensity = 0.4
    else:
        # M20.11.2 — content gesture matches the *content*, not just the
        # act of announcing. The classifier attaches a `mood_category`;
        # we resolve it through `primitives_for(category)` and validate
        # against the live registry. Falls back to `thoughtful1` when the
        # category has no live primitives (defence-in-depth).
        reg = default_registry()
        category = classified.mood_category or _mood_for_intent(classified.intent)
        pool = [p for p in primitives_for(category) if p in reg.all()]
        if pool:
            # M66 — recency-weighted draw (was the deterministic pool[0],
            # which played the identical body gesture for every notification
            # of one mood category).
            from ..expression.recency import weighted_pick
            body_prim = weighted_pick(pool) or pool[0]
        else:
            body_prim = "thoughtful1" if "thoughtful1" in reg.all() else None
        # M20.13 — wrap the body-mood primitive in an [opener, body, closer]
        # sequence cued to the TTS clip. Honours REACHY_NOTIFY_ANIM_OFF and
        # REACHY_NOTIFY_ANIM_MAX_STAGES so legacy users can revert to the
        # pre-M20.13 single-primitive behaviour. The motion executor walks
        # the list sequentially while TTS plays in parallel.
        primitives = _build_content_primitive_sequence(
            req, classified, body_prim=body_prim,
        )
        # M20.12 — when the per-notification LLM brief-mode toggle is ON
        # (default), ask the expression LLM to rephrase the notification as
        # a ≤140-char one-sentence spoken update. The interpreted text
        # REPLACES any sender-supplied spoken_announcement so brevity wins
        # over verbosity. Any LLM failure (no HF token, network, validation)
        # silently falls back to spoken_announcement → message; we WARN-log
        # but never go silent.
        interpreted: str | None = None
        if _pkg().interpret_mode_active():
            try:
                interpreted = n.interpret_notification_with_llm(req, classified)
            except Exception:
                log.exception(
                    "drainer: interpret_notification_with_llm raised — "
                    "falling back to spoken_announcement"
                )
                interpreted = None
            if interpreted:
                log.info(
                    "drainer: LLM-interpreted notification "
                    "(was %d chars, now %d chars)",
                    len(req.message or ""), len(interpreted),
                )
            else:
                log.warning(
                    "drainer: interpret_notification_with_llm returned None "
                    "— falling back to spoken_announcement / message"
                )
        announce_text = (
            interpreted
            or (classified.spoken_announcement if classified else None)
            or req.message
        )
        intensity = 0.85

    # Motor-gate: drop the body gesture so a busy-motor notification is
    # speech-only. A silent notification (no announce_text) then has nothing
    # left to play and is skipped below — its content is still stored for the
    # next conversation via the caller's pre-prompt append.
    if suppress_gesture:
        primitives = []

    content_voice = _validate_piper_voice(req.voice)
    # If announce_text is None (silent path) we don't bother pinning an
    # engine — the subconscious won't speak anyway. When we DO speak, we
    # default to piper (the configured default at M20.7).
    content_engine = DEFAULT_CONTENT_ENGINE if announce_text else None

    content_desire = MotionDesire(
        source="reaction",
        intent=desire_intent,           # type: ignore[arg-type]
        prosody=classified.prosody,     # type: ignore[arg-type]
        primitives=primitives,
        intensity=intensity,
        duration_hint_s=2.5,
        # Critical notifications must not be preempted mid-utterance.
        # Use effective_urgency so a sender-explicit critical cannot be
        # downgraded to interruptible by an LLM misclassification.
        interruptible=(effective_urgency(req.urgency,
                                         classified.urgency if classified else None)
                       != "critical"),
        announce_text=announce_text,
        announce_voice=content_voice,
        announce_engine=content_engine,
        urgent_broadcast=urgent,
        context=MotionDesireContext(
            last_user_utterance=None,
            tool_call_id=tool_call_id,
        ),
    )
    # Skip an empty content desire (silent + gesture suppressed → nothing to
    # play). Otherwise it would enqueue a no-op desire with no speech + no
    # motion.
    if announce_text or primitives:
        desires.append(content_desire)
    return desires
