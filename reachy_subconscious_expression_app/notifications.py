"""M20 — HA-compatible notification API.

External services (Home Assistant, push receivers, custom rest_command,
manual curl) POST a notification to our endpoint. The robot either
announces it immediately (if idle) or queues it.

Schema mirrors HA's notify.notify shape — `{message, title?, data?}` —
so HA's built-in `rest` notification platform can target us with zero
custom payload transformation. Our optional fields:
  - urgency: "low" | "medium" | "high" | "critical" (LLM-classified
              if absent)
  - source:  string identifier for debugging
  - data.classified: pre-computed classification dict (skips the LLM)

A notification is "received" when it lands on the queue. It's
"announced" when the subconscious draws it out, classifies (if needed),
generates a MotionDesire, and TTS-speaks the announcement.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field


log = logging.getLogger("notifications")

# M51 — persistent state moved off /tmp (tmpfs) onto ~/.local/state/reachy/.
# Env override (REACHY_NOTIFICATIONS_PATH) still wins so tests + advanced
# operators can redirect individual files without touching the rest.
from .state_paths import persistent_path as _persistent_path  # noqa: E402

DEFAULT_QUEUE_PATH = _persistent_path("REACHY_NOTIFICATIONS_PATH", "notifications.jsonl")


# ---- M21 fix (2026-05-17) — re-announce cap + exponential backoff -------
#
# Production bug: notification id 9c7c8f1c from agent:cc-dograh (urgency=
# high) replayed every 60s for 30+ minutes until manually ACKed. Root
# cause: `peek_due_for_announce` re-surfaces unACKed high/critical items
# indefinitely; the 60s `(source, message)` coalesce window gated the
# inter-fire interval but never stopped it.
#
# Cap: high/critical notifications stop auto-re-firing after
# `MAX_REANNOUNCE_COUNT` plays. They remain in pending (still ACKable via
# /notify/ack) but the drainer filters them out. A `burnedin` flag is
# attached to the queued record once the cap hits so the UI can surface it.
#
# Backoff: instead of a fixed 60s inter-fire interval for re-fires, we
# space them out geometrically: 60s after 1st, 180s after 2nd, 540s after
# 3rd (ratio 3). The FIRST fire is immediate; backoff only applies to
# RE-fires of the same id.

MAX_REANNOUNCE_COUNT = int(os.environ.get("REACHY_MAX_REANNOUNCE", "3"))

# Backoff schedule for RE-fires of the same notification id (in seconds).
# Geometric ratio 3 starting at 60s. announce_count=1 means the next fire
# is the 2nd fire, so we use schedule[0]=60s for the gap after the 1st
# fire. After we've exhausted the list, the cap (MAX_REANNOUNCE_COUNT)
# takes over and filters the item from peek_due_for_announce entirely.
_REANNOUNCE_BACKOFF_S: tuple[float, ...] = (60.0, 180.0, 540.0)


def _next_reannounce_delay(announce_count: int) -> float:
    """Return the minimum delay (seconds) before the next re-fire of a
    notification that has been announced `announce_count` times.

    announce_count==0 → 0.0 (first fire is always immediate).
    announce_count==1 → 60.0 (gap before the 2nd fire).
    announce_count==2 → 180.0 (gap before the 3rd fire).
    announce_count==3 → 540.0 (gap before the 4th fire — but the cap
                                normally prevents this from happening).
    Beyond the schedule, returns the last entry (defensive — cap should
    have filtered before this point).
    """
    if announce_count <= 0:
        return 0.0
    idx = announce_count - 1
    if idx < len(_REANNOUNCE_BACKOFF_S):
        return _REANNOUNCE_BACKOFF_S[idx]
    return _REANNOUNCE_BACKOFF_S[-1]

Urgency = Literal["low", "medium", "high", "critical"]
NotifyIntent = Literal["alert", "inform", "celebrate", "reminder", "question", "status"]
Prosody = Literal["calm", "warm", "energetic", "terse", "serious"]


class NotificationRequest(BaseModel):
    """Inbound payload shape. HA `rest` notify lines up with this."""
    model_config = ConfigDict(extra="ignore")

    message: str = Field(min_length=1)
    title: str | None = None
    urgency: Urgency | None = None
    source: str | None = None
    data: dict | None = None
    # M20.7 — caller can pick which piper voice the **content** announcement
    # uses. Validated against `tts.engines.PIPER_VOICES` at use-time; invalid
    # ids log a warning and fall back to the engine default. This does NOT
    # control the optional espeak "intro" line (intros are always espeak).
    voice: str | None = None
    # M20.7 — three-state intro toggle. None = auto (True if `source` looks
    # remote, False if it looks internal — see `_is_remote_source`). True
    # forces an espeak "Message from X." intro before the piper content;
    # False suppresses it.
    intro: bool | None = None
    # M20.7 — optional override for the intro text (e.g. "Reachy alert.").
    # When None, we synthesize "Message from <label>." via `_intro_label`.
    intro_text: str | None = None


# M20.11 — the 12 mood categories `pool_for_mood` knows about (mirrors
# `primitive_tags.Category`). Kept in sync with the M4 sweep finding.
MoodCategory = Literal[
    "calm", "curious", "joy", "excited", "playful", "proud",
    "love", "sad", "angry", "fearful", "bored", "shy",
]


# M20.11.1 — default intent → mood-category mapping used by the classifier
# and by the rule-based fallback when the LLM doesn't fill `mood_category`
# in. Keep the keys in sync with `NotifyIntent`.
INTENT_TO_MOOD: dict[str, MoodCategory] = {
    "alert":     "fearful",
    "inform":    "curious",
    "celebrate": "joy",
    "reminder":  "curious",
    "question":  "curious",
    "status":    "calm",
}


def _mood_for_intent(intent: str) -> MoodCategory:
    """Default mood category for a `NotifyIntent`. Falls back to 'curious'
    for any value not in the explicit mapping (forward-compatible with new
    intents added to NotifyIntent)."""
    return INTENT_TO_MOOD.get(intent, "curious")


class NotificationClassification(BaseModel):
    """Schema the expression LLM (or a hand override) fills in.

    M20.11 — gained `mood_category`, a `pool_for_mood`-compatible label that
    the drainer uses to pick the **content** desire's primitive. When the
    LLM doesn't supply it (older callers, hand-built classifications), the
    drainer derives a default via `_mood_for_intent(intent)`.
    """
    model_config = ConfigDict(extra="forbid")
    urgency: Urgency
    intent: NotifyIntent
    spoken_announcement: str = Field(min_length=1, max_length=240)
    prosody: Prosody = "calm"
    # M20.11 — optional. Drainer derives a sensible default from `intent`
    # when not supplied so old callers (and the rule-based fallback) keep
    # working without code change.
    mood_category: MoodCategory | None = None


# ---- M49.1 — request bodies for the /notify family ----------------------
#
# These exist so FastAPI auto-generates a requestBody schema in /openapi.json
# for the POST endpoints below. Without them the handlers accept a raw dict
# and external clients (e.g. cc-dograh) can't validate locally / generate
# typed SDKs — which lets unknown enum values silently fall back at the
# receiver. extra="ignore" on NotificationRequest preserves the M20 HA-
# notify.notify compatibility contract; these new ones are strict because
# they're small + new and there's no historical caller to protect.


class QuietRequest(BaseModel):
    """M20.8 — POST /notify/quiet body. All fields optional; an empty body
    means "use DEFAULT_QUIET_WINDOW_S (1800)"."""
    model_config = ConfigDict(extra="ignore")
    seconds: int | None = Field(default=None, ge=1)


class BatchSummaryLLMRequest(BaseModel):
    """M20.9 — POST /notify/batch_summary_llm body. `active` is required;
    a missing body now surfaces as 422 from the schema layer instead of
    silently defaulting to True (the old behaviour hid intent from the
    UI when a sender forgot the body)."""
    model_config = ConfigDict(extra="ignore")
    active: bool


IntroPoolMode = Literal["fixed", "by_source", "random_pool"]


class IntroPoolModeRequest(BaseModel):
    """M20.10 — POST /notify/intro_pool_mode body. Schema-level enum
    rejection surfaces invalid modes as 422 instead of the old runtime
    400 + "modes: [...]" payload."""
    model_config = ConfigDict(extra="ignore")
    mode: IntroPoolMode


class SnoozeRequest(BaseModel):
    """M21 fix — POST /notify/snooze/{id} + /notify/snooze_all body.
    Empty body / missing field → default snooze window (1h / 30min)."""
    model_config = ConfigDict(extra="ignore")
    seconds: int | None = Field(default=None, ge=1)


@dataclass
class QueuedNotification:
    id: str
    received_at: float
    request: dict     # raw NotificationRequest dict
    classified: dict | None = None  # NotificationClassification dict; filled at announce time
    delivered: bool = False           # subconscious spoke it (announce played)
    delivered_at: float | None = None
    # M21 — ACK lifecycle. Urgent notifications require an explicit ACK
    # from the user (or the LLM via the `mark_notification_delivered`
    # tool) before they can be cleared from the queue. Non-urgent
    # notifications auto-ACK at delivery time.
    acknowledged: bool = False
    acknowledged_at: float | None = None
    announce_count: int = 0           # how many times the subconscious has spoken it
    # M21 fix — flipped to True once announce_count >= MAX_REANNOUNCE_COUNT.
    # The notification stays in `pending` (still ACKable) but the drainer
    # filters it out of `peek_due_for_announce`. UI surfaces this state.
    burnedin: bool = False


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
        snoozed = snoozed_ids()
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
    global _DEFAULT_QUEUE
    if _DEFAULT_QUEUE is not None:
        return _DEFAULT_QUEUE

    if os.environ.get("MQTT_HOST"):
        try:
            # Local import: keeps the JSONL-only happy path free of any
            # paho dependency at module import time.
            from .notifications_mqtt import MQTTNotificationQueue
            mq = MQTTNotificationQueue(connect=False)
            if mq.connect():
                log.info("default_queue: using MQTT (host=%s)",
                         os.environ.get("MQTT_HOST"))
                _DEFAULT_QUEUE = mq
                return _DEFAULT_QUEUE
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

    _DEFAULT_QUEUE = NotificationQueue()
    return _DEFAULT_QUEUE


def _reset_default_queue_for_testing() -> None:
    """Clear the cached singleton so the next `default_queue()` re-picks
    based on the current environment. Test-only helper — production code
    has no reason to call this."""
    global _DEFAULT_QUEUE
    _DEFAULT_QUEUE = None


# ---- LLM classifier ------------------------------------------------------


def classify_notification(req: NotificationRequest, *,
                          model: str | None = None) -> NotificationClassification | None:
    """Use the expression LLM (gemma-4-26B-A4B-it by default, audited 6/6
    on this task 2026-05-16) to fill in urgency + intent + a spoken
    announcement. Returns None on failure; caller should fall back to a
    sensible default (e.g. urgency="medium", intent="inform").

    The endpoint can also accept a pre-classified payload in
    `data.classified`; that path bypasses the LLM entirely.
    """
    try:
        from .llm_models import EXPRESSION_DEFAULT_MODEL_ID, hf_router_base_url, hf_token
        import instructor
        from openai import OpenAI
    except Exception as e:
        log.warning("classify_notification: missing deps: %s", e)
        return None

    token = hf_token()
    if not token:
        log.warning("classify_notification: no HF_TOKEN; skipping classification")
        return None

    chosen_model = model or EXPRESSION_DEFAULT_MODEL_ID
    user_msg = req.message
    if req.title:
        user_msg = f"{req.title}: {req.message}"

    try:
        base = OpenAI(api_key=token, base_url=hf_router_base_url(), timeout=20.0)
        client = instructor.from_openai(base, mode=instructor.Mode.TOOLS)
        result = client.chat.completions.create(
            model=chosen_model,
            response_model=NotificationClassification,
            messages=[
                {"role": "system",
                 "content":
                    "Classify household notifications for a Reachy Mini robot.\n"
                    "spoken_announcement: what the robot says aloud — be brief, "
                    "natural, in second person. Max 80 chars when possible.\n"
                    "mood_category (M20.11): the body-language category the "
                    "robot should express WHILE speaking. Pick ONE of: "
                    "calm, curious, joy, excited, playful, proud, love, sad, "
                    "angry, fearful, bored, shy. Examples — fire/leak → fearful; "
                    "dishwasher finished → joy; doorbell → curious; idle status "
                    "→ calm; ack/confirmation → calm."},
                {"role": "user", "content": user_msg},
            ],
            max_retries=2,
        )
        # M20.11 — backfill `mood_category` if the model omitted it.
        if result.mood_category is None:
            result.mood_category = _mood_for_intent(result.intent)
        return result
    except Exception as e:
        log.warning("notification classify failed: %s", e)
        return None


# ---- M21.5 — silent-signaling helpers ------------------------------------


SILENT_URGENCIES = {"low", "medium"}


def should_signal_silently(req: NotificationRequest,
                           classified: NotificationClassification | None = None) -> bool:
    """M21.5 — Should this notification be signaled WITHOUT TTS?

    Returns True for low/medium urgency notifications: the subconscious
    plays a brief emotion primitive (no speech) and stores the content as
    a pending-chat-delivery item. When the user later engages (wake-word
    or voice), the conv-thread's pre-prompt includes the pending text so
    the LLM leads with it naturally.

    Critical/high notifications always announce immediately (TTS).
    """
    urgency = (classified.urgency if classified else None) or req.urgency or "medium"
    return urgency in SILENT_URGENCIES


def primitive_for_silent_signal(req: NotificationRequest,
                                classified: NotificationClassification | None = None) -> str:
    """Pick a soft, attention-drawing emotion primitive for a silent signal.

    No mood model dependency — uses the notification's intent/urgency:
      - 'reminder' / 'status'  → `thoughtful1` (calm head-tilt)
      - 'inform' / 'question'  → `curious1` (perked attention)
      - 'celebrate'            → `cheerful1` (gentle smile, no fanfare)
      - default                → `welcoming1`

    These are all real names in the tagged primitive registry.
    """
    intent = (classified.intent if classified else None) or "inform"
    return {
        "reminder": "thoughtful1",
        "status": "thoughtful1",
        "inform": "curious1",
        "question": "curious1",
        "celebrate": "cheerful1",
    }.get(intent, "welcoming1")


PRE_PROMPT_FILE = _persistent_path(
    "REACHY_PENDING_NOTIFICATIONS_PATH", "pending-notifications.jsonl"
)


def append_pre_prompt_entry(req: NotificationRequest,
                            classified: NotificationClassification | None = None,
                            *, path: Path | None = None) -> None:
    """Append a pending non-urgent notification to the conv-thread's
    pre-prompt file. The next time the conv-thread starts (wake-word
    fires), it reads this file + injects each entry as a system note so
    the LLM can lead with it naturally."""
    p = path or PRE_PROMPT_FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "ts": time.time(),
        "message": req.message,
        "title": req.title,
        "urgency": (classified.urgency if classified else None) or req.urgency or "medium",
        "intent": (classified.intent if classified else None) or "inform",
        "source": req.source,
    }
    with p.open("a") as f:
        f.write(json.dumps(entry) + "\n")


def consume_pre_prompt(path: Path | None = None) -> list[dict]:
    """Conv-thread calls this at start. Returns the list of pending
    entries + clears the file (one-shot delivery)."""
    p = path or PRE_PROMPT_FILE
    if not p.exists():
        return []
    rows: list[dict] = []
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except Exception:
            continue
    try:
        p.unlink()
    except Exception:
        pass
    return rows


def format_pre_prompt_block(entries: list[dict]) -> str:
    """Render pending non-urgent notifications as a system-prompt addendum
    the conv-thread prepends at session start. Empty if no entries."""
    if not entries:
        return ""
    lines = ["", "## Pending notifications (signaled silently while you were away)", ""]
    for e in entries[-10:]:   # cap to last 10 to keep prompt bounded
        urg = e.get("urgency", "medium")
        title = e.get("title") or ""
        msg = e.get("message", "")
        prefix = f"[{urg}] "
        if title:
            lines.append(f"- {prefix}{title}: {msg}")
        else:
            lines.append(f"- {prefix}{msg}")
    lines.append("")
    lines.append(
        "Lead with the most relevant of these — naturally, in the user's first turn."
    )
    return "\n".join(lines)


def fallback_classification(req: NotificationRequest) -> NotificationClassification:
    """When the LLM is unavailable, build a sensible default.

    M20.11 — also fills `mood_category` from `_mood_for_intent(intent)` so
    the drainer can still pick a content-typed gesture without an LLM.
    """
    text = req.message
    if req.title:
        text = f"{req.title}. {req.message}"
    urgency: Urgency = req.urgency or "medium"
    intent: NotifyIntent = "alert" if urgency in ("high", "critical") else "inform"
    return NotificationClassification(
        urgency=urgency,
        intent=intent,
        spoken_announcement=text[:240],
        prosody="serious" if urgency == "critical" else "calm",
        mood_category=_mood_for_intent(intent),
    )


# ---- M20.8 — quiet mode (batched non-critical notifications) -------------
#
# When quiet mode is active, the drainer SKIPS non-critical notifications
# (low/medium/high urgency) without marking them delivered. They accumulate
# in the queue. Critical urgency ALWAYS bypasses quiet mode — emergencies
# (fire/leak/alarm) must reach the human immediately.
#
# When the quiet window EXPIRES, the next drainer tick collects the still-
# pending notifications and (if 2+) builds ONE batched-summary MotionDesire
# instead of the usual one-per-tick. All batched items are then marked
# delivered+ack'd and a fresh quiet window is opened.
#
# State lives in a single epoch-int file (M51: ~/.local/state/reachy/quiet-until;
# env REACHY_QUIET_FILE wins). If missing, quiet mode is OFF. If present + > now,
# drainer is in quiet mode. Tests substitute the path via the module-level QUIET_FILE.

QUIET_FILE = _persistent_path("REACHY_QUIET_FILE", "quiet-until")
DEFAULT_QUIET_WINDOW_S = 1800   # 30 minutes


def _quiet_file() -> Path:
    """Indirection so tests can monkeypatch QUIET_FILE between calls."""
    return QUIET_FILE


def quiet_mode_until() -> float | None:
    """Return the epoch float quiet mode is set to expire at, or None
    if no quiet file exists / it can't be parsed."""
    p = _quiet_file()
    if not p.exists():
        return None
    try:
        return float(p.read_text().strip())
    except Exception:
        return None


def quiet_mode_active(now: float | None = None) -> bool:
    """True iff a quiet file exists AND its epoch is strictly > now."""
    until = quiet_mode_until()
    if until is None:
        return False
    n = now if now is not None else time.time()
    return until > n


def set_quiet_window(seconds: float = DEFAULT_QUIET_WINDOW_S) -> float:
    """Write `now + seconds` into the quiet file, creating parents.
    Returns the new `until` epoch."""
    p = _quiet_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    until = time.time() + float(seconds)
    p.write_text(str(until))
    return until


def clear_quiet_mode() -> bool:
    """Delete the quiet file if present. Returns True if a file was
    actually removed."""
    p = _quiet_file()
    if not p.exists():
        return False
    try:
        p.unlink()
        return True
    except FileNotFoundError:
        return False


def _is_critical(req: NotificationRequest,
                 classified: NotificationClassification | None = None) -> bool:
    """Quiet-mode bypass predicate. Only `critical` skips the gate; high
    is loud but still batchable."""
    urgency = (classified.urgency if classified else None) or req.urgency
    return urgency == "critical"


# ---- M20.9 — LLM-summarised batch toggle ---------------------------------
#
# When ON (default), the expiry-batch path feeds the queued non-critical
# notifications to the expression LLM and uses the returned one-sentence
# summary as the spoken `announce_text` for the batch desire. When OFF,
# the rule-based concatenation in `_build_batch_summary_desire` is used.
#
# State lives in a single file (M51: ~/.local/state/reachy/batch-summary-llm;
# env REACHY_BATCH_SUMMARY_LLM_FILE wins). Missing file → default (ON).
# "1"/"0" content toggles explicitly so the subconscious (a separate process
# from the WebUI) can read the WebUI's toggle without IPC. Tests substitute
# the path via the module-level `BATCH_SUMMARY_LLM_FILE`.

BATCH_SUMMARY_LLM_FILE = _persistent_path(
    "REACHY_BATCH_SUMMARY_LLM_FILE", "batch-summary-llm"
)
DEFAULT_BATCH_SUMMARY_LLM_ON = True


def _batch_summary_llm_file() -> Path:
    """Indirection so tests can monkeypatch BATCH_SUMMARY_LLM_FILE."""
    return BATCH_SUMMARY_LLM_FILE


def batch_summary_llm_active() -> bool:
    """True if the LLM summariser is enabled.

    Defaults to `DEFAULT_BATCH_SUMMARY_LLM_ON` (True) when the toggle file
    is missing or unreadable. The file contains "1" (on) or "0" (off);
    whitespace and case are tolerated.
    """
    p = _batch_summary_llm_file()
    if not p.exists():
        return DEFAULT_BATCH_SUMMARY_LLM_ON
    try:
        raw = p.read_text().strip().lower()
    except Exception:
        return DEFAULT_BATCH_SUMMARY_LLM_ON
    if raw == "0":
        return False
    if raw == "1":
        return True
    return DEFAULT_BATCH_SUMMARY_LLM_ON


def set_batch_summary_llm(active: bool) -> None:
    """Write "1" or "0" into the toggle file (creating parents)."""
    p = _batch_summary_llm_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("1" if active else "0")


def clear_batch_summary_llm() -> bool:
    """Delete the toggle file, reverting to the default. Returns True iff
    a file was actually removed."""
    p = _batch_summary_llm_file()
    if not p.exists():
        return False
    try:
        p.unlink()
        return True
    except FileNotFoundError:
        return False


class BatchSummary(BaseModel):
    """M20.9 — schema the expression LLM fills in for the batched announce."""
    model_config = ConfigDict(extra="forbid")
    summary: str = Field(
        min_length=1, max_length=280,
        description=(
            "One natural-sounding sentence summarising the notifications; "
            "ready to be spoken by TTS."
        ),
    )


def summarise_batch_with_llm(notifications: list,
                             *, model: str | None = None) -> str | None:
    """M20.9 — feed the queued notifications to the expression LLM and
    return ONE natural-sounding sentence the TTS can speak.

    `notifications` is a list of `QueuedNotification`. We render each as
    `"[urgency] from {label}: {message}"` (label via `_intro_label`) and
    ask `gemma-4-26B-A4B-it` (the same instructor-tools setup as
    `classify_notification`) for a `BatchSummary`.

    Returns the summary string on success, `None` on any failure (missing
    HF token, network error, validation failure, missing deps). Caller is
    expected to fall back to the rule-based concatenation in that case.
    """
    try:
        from .llm_models import EXPRESSION_DEFAULT_MODEL_ID, hf_router_base_url, hf_token
        import instructor
        from openai import OpenAI
    except Exception as e:
        log.warning("summarise_batch_with_llm: missing deps: %s", e)
        return None

    token = hf_token()
    if not token:
        log.warning("summarise_batch_with_llm: no HF_TOKEN; skipping")
        return None

    if not notifications:
        return None

    # Render the backlog as a numbered list the LLM can chew on.
    lines: list[str] = []
    for i, q in enumerate(notifications, 1):
        try:
            req = NotificationRequest.model_validate(q.request)
        except Exception:
            continue
        label = _intro_label(req)
        urgency = (req.urgency or "medium")
        msg = (req.message or "").strip()
        lines.append(f"{i}. [{urgency}] from {label}: {msg}")
    if not lines:
        return None
    user_msg = "\n".join(lines)

    chosen_model = model or EXPRESSION_DEFAULT_MODEL_ID
    try:
        base = OpenAI(api_key=token, base_url=hf_router_base_url(), timeout=20.0)
        client = instructor.from_openai(base, mode=instructor.Mode.TOOLS)
        result = client.chat.completions.create(
            model=chosen_model,
            response_model=BatchSummary,
            messages=[
                {"role": "system",
                 "content":
                    "You are summarising a backlog of household notifications "
                    "for a voice assistant. Output ONE sentence, max 25 words, "
                    "that conveys what the listener missed. Group related items. "
                    "Be natural, not robotic. No greetings, no preamble."},
                {"role": "user", "content": user_msg},
            ],
            max_retries=2,
        )
        return result.summary
    except Exception as e:
        log.warning("summarise_batch_with_llm failed: %s", e)
        return None


# ---- M20.12 — per-notification LLM brief mode ----------------------------
#
# When ON (default), every notification's spoken text is run through the
# expression LLM to produce a brief ≤140-char one-sentence rephrase before
# TTS. The interpreted text REPLACES any sender-provided
# `spoken_announcement` so brevity wins over verbosity. Any LLM failure
# (missing HF token, network error, validation, missing deps) silently
# falls back to the existing `spoken_announcement` (or `message` if
# absent) and logs WARN — never silence.
#
# State lives in a single file (M51: ~/.local/state/reachy/interpret-mode;
# env REACHY_INTERPRET_MODE_FILE wins), mirroring the M20.9 batch_summary_llm
# file contract. Missing file → default ON. "1"/"0" content toggles explicitly
# so the subconscious (separate process from the WebUI) can read the WebUI's
# toggle without IPC. Tests substitute the path via the module-level
# `INTERPRET_MODE_FILE`.

INTERPRET_MODE_FILE = _persistent_path(
    "REACHY_INTERPRET_MODE_FILE", "interpret-mode"
)
DEFAULT_INTERPRET_MODE_ON = True


def _interpret_mode_file() -> Path:
    """Indirection so tests can monkeypatch INTERPRET_MODE_FILE."""
    return INTERPRET_MODE_FILE


def interpret_mode_active() -> bool:
    """True if the per-notification LLM brevity rephrase is enabled.

    Defaults to `DEFAULT_INTERPRET_MODE_ON` (True) when the toggle file is
    missing or unreadable. The file contains "1" (on) or "0" (off);
    whitespace and case are tolerated.
    """
    p = _interpret_mode_file()
    if not p.exists():
        return DEFAULT_INTERPRET_MODE_ON
    try:
        raw = p.read_text().strip().lower()
    except Exception:
        return DEFAULT_INTERPRET_MODE_ON
    if raw == "0":
        return False
    if raw == "1":
        return True
    return DEFAULT_INTERPRET_MODE_ON


def set_interpret_mode(active: bool) -> None:
    """Write "1" or "0" into the toggle file (creating parents)."""
    p = _interpret_mode_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("1" if active else "0")


def clear_interpret_mode() -> bool:
    """Delete the toggle file, reverting to the default. Returns True iff
    a file was actually removed."""
    p = _interpret_mode_file()
    if not p.exists():
        return False
    try:
        p.unlink()
        return True
    except FileNotFoundError:
        return False


class InterpretModeRequest(BaseModel):
    """M20.12 — POST /notify/interpret_mode body. `active` is required;
    a missing body surfaces as 422 from the schema layer (mirrors the
    M20.9 / M49.1 convention for /notify-family toggles)."""
    model_config = ConfigDict(extra="ignore")
    active: bool


class InterpretedNotification(BaseModel):
    """M20.12 — schema the expression LLM fills in for the brief rephrase.

    Single field `text` ≤140 chars: one natural-sounding sentence ready for
    TTS. Sender-supplied spoken_announcement is replaced by this when the
    interpret_mode toggle is ON.
    """
    model_config = ConfigDict(extra="forbid")
    text: str = Field(
        min_length=1, max_length=140,
        description=(
            "One natural-sounding sentence (≤140 chars) summarising the "
            "notification for TTS playback. No CLI/technical noise. Do not "
            "add information not present in the input."
        ),
    )


def interpret_notification_with_llm(
    req: NotificationRequest,
    classified: NotificationClassification | None,
    *, model: str | None = None,
) -> str | None:
    """M20.12 — ask the expression LLM to rephrase a single notification as
    one brief spoken sentence (≤140 chars).

    Inputs: `message + title + source + urgency + intent` (classified.intent
    when available). Output: the brief `text` string, or `None` on any
    failure (missing HF token, network, validation, missing deps). Caller
    is expected to fall back to `classified.spoken_announcement` (or
    `req.message`) in that case.
    """
    try:
        from .llm_models import EXPRESSION_DEFAULT_MODEL_ID, hf_router_base_url, hf_token
        import instructor
        from openai import OpenAI
    except Exception as e:
        log.warning("interpret_notification_with_llm: missing deps: %s", e)
        return None

    token = hf_token()
    if not token:
        log.warning("interpret_notification_with_llm: no HF_TOKEN; skipping")
        return None

    intent = (classified.intent if classified else None) or "unknown"
    urgency = (
        (classified.urgency if classified else None)
        or req.urgency
        or "medium"
    )
    title = (req.title or "(none)").strip() or "(none)"
    message = (req.message or "").strip()
    source = req.source or "(unknown)"

    user_msg = (
        f"Source: {source}\n"
        f"Urgency: {urgency}\n"
        f"Intent: {intent}\n"
        f"Title: {title}\n"
        f"Message: {message}\n"
    )

    chosen_model = model or EXPRESSION_DEFAULT_MODEL_ID
    try:
        base = OpenAI(api_key=token, base_url=hf_router_base_url(), timeout=20.0)
        client = instructor.from_openai(base, mode=instructor.Mode.TOOLS)
        result = client.chat.completions.create(
            model=chosen_model,
            response_model=InterpretedNotification,
            messages=[
                {"role": "system",
                 "content":
                    "Rewrite the notification as ONE brief spoken sentence "
                    "(≤140 chars). Keep the key information; drop CLI / "
                    "technical noise; use natural spoken English. Do NOT "
                    "add information that is not in the input. No greetings, "
                    "no preamble."},
                {"role": "user", "content": user_msg},
            ],
            max_retries=2,
        )
        return result.text.strip()
    except Exception as e:
        log.warning("interpret_notification_with_llm failed: %s", e)
        return None


# ---- M20.10 — pre-announce wind-up gesture (intro attention pool) --------
#
# Before M20.10, the espeak intro desire's primitive was hardcoded to
# `thoughtful1`. M20.10 turns that into a SOURCE-SHAPED choice so the body
# language says "I have something to tell you" *before* the voice does —
# attentive1 for an agent message, curious1 for an HA event, etc.
#
# A file-backed toggle at `/tmp/reachy-intro-pool-mode` controls how the
# pool is consumed:
#   "fixed"        → always use INTRO_FIXED_PRIMITIVE (M20.7 behaviour).
#   "by_source"    → pick the source-mapped pool's first entry (default).
#   "random_pool"  → pick a random entry from the union of all pools.
# Missing file / unreadable / unknown value → defaults to "by_source".
#
# The drainer stays single-threaded inside the subconscious process; this
# toggle is a tiny IPC so the WebUI (a separate process) can flip it. Same
# pattern as the M20.8 quiet-mode + M20.9 batch-summary-llm toggles above.

# Fallback primitive when a source isn't mapped or the chosen primitive
# turns out not to be in the live registry. `attentive1` is a calm, neutral
# attention-getter — confirmed present by the M3+M4 registry sweep
# (2026-05-16). `serious1` is NOT in the live emotions library (per the
# same sweep), so `system:` falls back to `attentive1` here.
INTRO_FALLBACK_PRIMITIVE = "attentive1"

# Backwards-compat constant: M20.7 hardcoded `thoughtful1`. The "fixed"
# pool mode preserves that exact behaviour.
INTRO_FIXED_PRIMITIVE = "thoughtful1"

# M20.10.1 — sender-shaped intro pool. Source prefix → ordered list of
# attention primitives. ALL names are validated against the live registry
# at choose-time; unknowns fall back to INTRO_FALLBACK_PRIMITIVE so the
# drainer never blocks on a missing primitive.
INTRO_ATTENTION_POOL: dict[str, list[str]] = {
    "agent":   ["attentive1"],
    "ha":      ["curious1"],
    "mcp":     ["curious1"],
    "rss":     ["thoughtful1"],
    "weather": ["thoughtful1"],
    # `serious1` doesn't exist in the live emotions library (M3+M4 sweep);
    # the closest in-spirit primitive that does exist is `attentive1`.
    "system":  ["attentive1"],
    "remote":  ["attentive1"],
}

INTRO_POOL_MODE_FILE = _persistent_path(
    "REACHY_INTRO_POOL_MODE_FILE", "intro-pool-mode"
)
INTRO_POOL_MODES = ("fixed", "by_source", "random_pool")
DEFAULT_INTRO_POOL_MODE = "by_source"


def _intro_pool_mode_file() -> Path:
    """Indirection so tests can monkeypatch INTRO_POOL_MODE_FILE."""
    return INTRO_POOL_MODE_FILE


def intro_pool_mode_active() -> str:
    """Return the active intro-pool mode ("fixed" / "by_source" / "random_pool").

    Missing file, unreadable, or unrecognised value → DEFAULT_INTRO_POOL_MODE
    ("by_source"). Trailing whitespace and case are tolerated.
    """
    p = _intro_pool_mode_file()
    if not p.exists():
        return DEFAULT_INTRO_POOL_MODE
    try:
        raw = p.read_text().strip().lower()
    except Exception:
        return DEFAULT_INTRO_POOL_MODE
    if raw in INTRO_POOL_MODES:
        return raw
    return DEFAULT_INTRO_POOL_MODE


def set_intro_pool_mode(mode: str) -> str:
    """Write the chosen mode to the toggle file (creating parents).

    Unknown values are rejected with a ValueError so the UI can show an
    error instead of silently accepting garbage. Returns the persisted
    mode for callers that want to echo it back.
    """
    mode_l = (mode or "").strip().lower()
    if mode_l not in INTRO_POOL_MODES:
        raise ValueError(
            f"intro_pool_mode must be one of {INTRO_POOL_MODES}; got {mode!r}"
        )
    p = _intro_pool_mode_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(mode_l)
    return mode_l


def clear_intro_pool_mode() -> bool:
    """Delete the toggle file, reverting to the default. Returns True iff
    a file was actually removed."""
    p = _intro_pool_mode_file()
    if not p.exists():
        return False
    try:
        p.unlink()
        return True
    except FileNotFoundError:
        return False


def _source_prefix(source: str | None) -> str | None:
    """Map a notification source string to its INTRO_ATTENTION_POOL key.

    Inputs use a colon separator (`ha:binary_sensor.front_door`,
    `agent:hermes`, etc.). Bare sources (no colon) return None so the
    drainer falls back to INTRO_FALLBACK_PRIMITIVE.
    """
    if not source:
        return None
    if ":" not in source:
        return None
    prefix = source.split(":", 1)[0].strip().lower()
    return prefix or None


def _pick_intro_primitive(req: NotificationRequest, registry) -> str | None:
    """M20.10 — pick the intro desire's primitive per the active pool mode.

    Resolution:
      - "fixed"       → INTRO_FIXED_PRIMITIVE if present, else fallback.
      - "by_source"   → INTRO_ATTENTION_POOL[prefix][0] if present, else
                        fallback. Unknown prefix → fallback.
      - "random_pool" → uniform pick from the deduped union of all pool
                        entries that exist in the registry, else fallback.

    Returns None ONLY if every candidate (chosen + fallback) is absent from
    the live registry — in that case the caller emits an intro desire with
    no primitive (the espeak line still plays).
    """
    all_p = registry.all()

    def _alive(name: str | None) -> str | None:
        return name if name and name in all_p else None

    mode = intro_pool_mode_active()

    if mode == "fixed":
        return _alive(INTRO_FIXED_PRIMITIVE) or _alive(INTRO_FALLBACK_PRIMITIVE)

    if mode == "random_pool":
        import random
        union: list[str] = []
        seen: set[str] = set()
        for names in INTRO_ATTENTION_POOL.values():
            for n in names:
                if n not in seen and n in all_p:
                    seen.add(n)
                    union.append(n)
        if union:
            return random.choice(union)
        return _alive(INTRO_FALLBACK_PRIMITIVE)

    # default / "by_source"
    prefix = _source_prefix(req.source)
    if prefix is not None:
        for name in INTRO_ATTENTION_POOL.get(prefix, []):
            alive = _alive(name)
            if alive:
                return alive
    return _alive(INTRO_FALLBACK_PRIMITIVE)


# ---- M20.13 — animated body during notification delivery -----------------
#
# Today the content desire picks ONE primitive and the body freezes for the
# 5-30s of TTS playback. M20.13 replaces that with a 3-stage primitive
# sequence cued to the TTS clip:
#
#   opener (~2s)  — attention-pool pick (same per-source pool M20.10 uses
#                   for the intro desire). Re-uses the existing toggle so
#                   user preferences flow through.
#   body   (~2-3s)— mood-matched emotion from `pool_for_mood(category)`
#                   (same picker M20.11 uses today).
#   closer (~2s)  — resolution gesture from a small "settle" pool. Critical
#                   urgency picks from a stricter pool instead of the gentle
#                   settle so an emergency announcement doesn't end with a
#                   reassuring nod.
#
# Sequencing semantics (enforced in motion_executor when len(primitives)>1):
#   * TTS finishes BEFORE sequence completes → current stage finishes then
#     stops (no mid-primitive truncation — looks jerky).
#   * TTS finishes AFTER sequence → closer HOLDS (we wait for aplay on the
#     final stage; no re-loop because re-looping feels neurotic).
#   * No two adjacent same primitive: diversity guard re-rolls once with a
#     same-name exclusion; accepts after one re-roll to bound work.
#
# Env opt-outs:
#   * REACHY_NOTIFY_ANIM_OFF=1   → legacy single-primitive behaviour.
#   * REACHY_NOTIFY_ANIM_MAX_STAGES=N (default 3) → caps stages. N=1 is
#     effectively the same as ANIM_OFF.

# Gentle resolution-gesture pool (used for non-critical content). Ordered:
# preferred first, fall-throughs after. All names validated against the
# live registry at pick-time; absent names are skipped silently.
NOTIFY_CLOSER_POOL: list[str] = ["nod1", "settle1", "welcoming1", "thoughtful1"]

# Stricter closer for `critical` urgency notifications. We don't want a
# smoke-alarm announcement to end with a gentle "settle1" — picks something
# that keeps the body on-watch through the end of the utterance.
NOTIFY_CLOSER_POOL_CRITICAL: list[str] = ["attentive1", "irritated1", "surprised1"]

# Defence-in-depth fallback if neither pool has a live primitive: use the
# same ultimate fallback the intro picker uses, so the body still moves.
NOTIFY_CLOSER_FALLBACK: str = "thoughtful1"


def _notify_anim_off() -> bool:
    """REACHY_NOTIFY_ANIM_OFF=1 (or true/yes/on) → revert to single-primitive
    legacy behaviour. Anything else (including unset) → animated."""
    import os
    raw = (os.environ.get("REACHY_NOTIFY_ANIM_OFF") or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def _notify_anim_max_stages() -> int:
    """REACHY_NOTIFY_ANIM_MAX_STAGES caps the sequence length. Default 3.
    Values <1 are clamped to 1; non-integer values fall back to the default."""
    import os
    raw = (os.environ.get("REACHY_NOTIFY_ANIM_MAX_STAGES") or "").strip()
    if not raw:
        return 3
    try:
        n = int(raw)
    except ValueError:
        return 3
    return max(1, n)


def _pick_closer_primitive(urgency: str | None, registry,
                            avoid: str | None = None) -> str | None:
    """Pick the resolution-gesture primitive for the content desire.

    Critical urgency picks from NOTIFY_CLOSER_POOL_CRITICAL; everything else
    uses NOTIFY_CLOSER_POOL. `avoid` is the name picked for the previous
    (body) stage — we skip it on the first pass so adjacent stages don't
    duplicate. If the entire pool collapses to the avoided name, we accept
    it (per spec: re-roll ONCE, then accept).

    Returns None only when BOTH the chosen pool and the fallback are absent
    from the live registry — caller then drops the closer stage.
    """
    all_p = registry.all()
    pool = (
        NOTIFY_CLOSER_POOL_CRITICAL
        if urgency == "critical"
        else NOTIFY_CLOSER_POOL
    )
    # First pass: prefer pool entries that exist AND differ from `avoid`.
    for name in pool:
        if name in all_p and name != avoid:
            return name
    # Re-roll: every live pool entry equals `avoid` — accept it (still better
    # than dropping the closer stage entirely).
    for name in pool:
        if name in all_p:
            return name
    # Fallback (also subject to the same accept-if-equal rule).
    if NOTIFY_CLOSER_FALLBACK in all_p:
        return NOTIFY_CLOSER_FALLBACK
    return None


def _build_content_primitive_sequence(
    req: NotificationRequest,
    classified: NotificationClassification,
    *,
    body_prim: str | None,
) -> list[str]:
    """M20.13 — assemble the [opener, body, closer] primitive list for the
    content desire.

    `body_prim` is the mood-matched primitive the caller has already chosen
    (per M20.11). We tuck the opener BEFORE it and a closer AFTER, dropping
    any stage whose primitive collapses to None.

    Honours REACHY_NOTIFY_ANIM_OFF and REACHY_NOTIFY_ANIM_MAX_STAGES so
    legacy users can pin the old single-primitive behaviour. Returns
    `[body_prim]` (or `[]`) when animation is disabled, matching pre-M20.13.
    """
    from .primitives import default_registry

    # Legacy mode: just return the body primitive (or empty), no opener/closer.
    if _notify_anim_off():
        return [body_prim] if body_prim else []

    max_stages = _notify_anim_max_stages()
    if max_stages <= 1:
        return [body_prim] if body_prim else []

    reg = default_registry()

    # Opener — re-use the M20.10 intro picker so user toggles (fixed /
    # by_source / random_pool) flow through to the content sequence too.
    opener = _pick_intro_primitive(req, reg)
    # Diversity guard: if opener == body, re-roll the opener against the
    # source pool excluding the body. Falls back to attentive1 if every
    # candidate collides; per spec we then accept the dupe rather than
    # dropping the stage.
    if opener and body_prim and opener == body_prim:
        opener = _reroll_opener_excluding(req, reg, exclude=body_prim) or opener

    seq: list[str] = []
    if opener:
        seq.append(opener)
    if body_prim:
        seq.append(body_prim)

    if max_stages >= 3:
        urgency = (classified.urgency if classified else None) or req.urgency
        closer = _pick_closer_primitive(urgency, reg, avoid=body_prim)
        if closer:
            seq.append(closer)

    # Final adjacent-dedupe sweep: in the (rare) case the body stage was
    # absent and opener/closer ended up identical (or pool reorder produced
    # adjacents), collapse adjacent dupes by dropping the later occurrence.
    deduped: list[str] = []
    for name in seq:
        if deduped and deduped[-1] == name:
            continue
        deduped.append(name)
    return deduped


def _reroll_opener_excluding(
    req: NotificationRequest, registry, *, exclude: str,
) -> str | None:
    """Pick an opener that is NOT `exclude`. Walks the same per-source pool
    the intro picker uses, then falls back to the union of all pools, then
    to INTRO_FALLBACK_PRIMITIVE. Returns None if every candidate matches
    `exclude` (caller will then accept the dupe per the diversity-guard
    spec)."""
    all_p = registry.all()
    prefix = _source_prefix(req.source)
    if prefix is not None:
        for name in INTRO_ATTENTION_POOL.get(prefix, []):
            if name != exclude and name in all_p:
                return name
    # Union pass — any pool entry that differs from `exclude`.
    seen: set[str] = set()
    for names in INTRO_ATTENTION_POOL.values():
        for n in names:
            if n in seen:
                continue
            seen.add(n)
            if n != exclude and n in all_p:
                return n
    if INTRO_FALLBACK_PRIMITIVE != exclude and INTRO_FALLBACK_PRIMITIVE in all_p:
        return INTRO_FALLBACK_PRIMITIVE
    return None


# ---- M20.6 — last-mile drainer: notifications → desires queue ------------
#
# The notification queue (JSONL or MQTT) accumulates. The desires queue is
# what the subconscious motor loop actually pulls. Without a bridge,
# notifications never reach the robot's body. This drainer runs once per
# subconscious tick, picks at most one pending notification, classifies it,
# and enqueues a MotionDesire.
#
# Safety properties (see DESIGN's "Notification → desire path"):
#   1. Singleton enforcement is delegated to M1.7 motor_lock — only one
#      subconscious process owns the motors, so only one drainer is ever
#      running. No new mutex/thread.
#   2. Rate cap (`max_per_tick`, default 1): even if 100 notifications are
#      pending, only one becomes a desire per tick. The motor pipeline gets
#      a smooth trickle, not a flood.
#   3. Coalesce window (default 60s): identical (source, message) pairs
#      fired in quick succession collapse to a single utterance. The
#      duplicates are mark_delivered'd so they drain out without firing.
#   4. Backpressure (default 5): if the desires queue is already deep,
#      skip this tick entirely. Lets the motors catch up.
#
# Intent mapping (NotifyIntent → MotionDesire Intent):
#   - alert / question → "alert" (high arousal, attention-grabbing)
#   - celebrate        → "amused"
#   - inform / reminder/ status → "curious" (calm engagement)
# Prosody is passthrough — both schemas share the same Literal set.


_NOTIFY_TO_DESIRE_INTENT = {
    "alert":     "alert",
    "question":  "alert",
    "celebrate": "amused",
    "inform":    "curious",
    "reminder":  "curious",
    "status":    "calm",
}


# M20.7 — prefixes that mark a notification source as "remote" (i.e. not
# the robot's own internal subsystems). Remote sources auto-get the espeak
# intro line; internal sources don't.
_REMOTE_SOURCE_PREFIXES = (
    "ha:", "agent:", "mcp:", "rss:", "weather:", "system:", "remote:",
)
_INTERNAL_SOURCES = {"narrator", "reaction", "ambient", "rest", ""}


def _is_remote_source(source: str | None) -> bool:
    """M20.7 — True iff the source string identifies a remote/external
    sender that should get the two-step espeak-intro + piper-content
    delivery by default.

    Remote: starts with one of `_REMOTE_SOURCE_PREFIXES` (ha:, agent:,
    mcp:, rss:, weather:, system:, remote:).
    Internal: bare names like `narrator`, `reaction`, `ambient`, `rest`,
    `""`, or `None`. These default to no intro.
    """
    if not source:
        return False
    if source in _INTERNAL_SOURCES:
        return False
    return source.startswith(_REMOTE_SOURCE_PREFIXES)


def _intro_label(req: NotificationRequest) -> str:
    """M20.7 — short friendly label for the espeak intro line.

    Resolution order:
      1. `req.title` if set (truncated to ~30 chars).
      2. source `ha:<entity_id>` → "Home Assistant <entity-domain words>".
         e.g. `ha:binary_sensor.front_door` → "Home Assistant front door".
      3. source `agent:<name>` → "Agent <Name>" (titlecased).
      4. source `mcp:<bridge>` → the bridge name.
      5. fall back to the source verbatim, or "remote" if empty.
    """
    if req.title:
        t = req.title.strip()
        return t if len(t) <= 30 else t[:30].rstrip()
    src = req.source or ""
    if src.startswith("ha:"):
        rest = src[3:]
        # Strip the entity domain prefix (binary_sensor.front_door → front_door)
        if "." in rest:
            rest = rest.split(".", 1)[1]
        # Underscores → spaces for spoken naturalness
        spoken = rest.replace("_", " ").strip()
        return f"Home Assistant {spoken}" if spoken else "Home Assistant"
    if src.startswith("agent:"):
        name = src[len("agent:"):].strip()
        return f"Agent {name.title()}" if name else "Agent"
    if src.startswith("mcp:"):
        bridge = src[len("mcp:"):].strip()
        return bridge or "MCP bridge"
    return src or "remote"


def _resolve_intro_flag(req: NotificationRequest) -> bool:
    """M20.7 — apply the three-state semantics for `req.intro`.

    Explicit True/False wins. None → True iff `_is_remote_source(req.source)`.
    """
    if req.intro is not None:
        return bool(req.intro)
    return _is_remote_source(req.source)


def _validate_piper_voice(voice: str | None) -> str | None:
    """M20.7 — return `voice` if it's in the piper catalog, else None +
    log a warning. None inputs pass through silently."""
    if not voice:
        return None
    try:
        from .tts.engines import PIPER_VOICES
    except Exception as e:
        log.warning("piper voice validation: can't import catalog (%s); "
                    "passing voice=%r through unchanged", e, voice)
        return voice
    if voice in PIPER_VOICES:
        return voice
    log.warning("piper voice %r is not in the catalog (%s); falling back "
                "to engine default", voice, ", ".join(PIPER_VOICES))
    return None


# ---- M21 fix — persistent + normalized coalesce state -------------------
#
# Pre-fix: a module-level dict keyed by (source, message) verbatim. Reset
# on every subconscious restart; case-sensitive on source; whitespace-
# sensitive on message; no protection against same-content-different-id
# floods.
#
# Post-fix: same dict shape but
#   - keys are normalized: source.strip().lower() + message.strip();
#   - state is loaded from / written to a JSON file so a flood pre-restart
#     doesn't restart fresh (defends against MQTT-replay storms);
#   - a parallel content-hash map gives observability across sources
#     (long-message near-dupes from two HA sensors).

# File-backed coalesce state. Env-overridable for tests.
# M51: default lives in ~/.local/state/reachy/ rather than /tmp tmpfs.
COALESCE_STATE_FILE = _persistent_path(
    "REACHY_COALESCE_STATE_FILE", "coalesce-state.json"
)

# Cap on persisted entries beyond which we prune. Kept generous; the
# pruner sweeps anything older than max(coalesce_window) * 2.
_COALESCE_PRUNE_MAX_AGE_S = max(_REANNOUNCE_BACKOFF_S) * 2  # 1080s default


def _coalesce_state_file() -> Path:
    """Indirection so tests can monkeypatch COALESCE_STATE_FILE between
    calls (or env-override via REACHY_COALESCE_STATE_FILE)."""
    return COALESCE_STATE_FILE


def _str_key(source_norm: str, message_norm: str) -> str:
    """Serialize a normalized (source, message) tuple to a single string
    for on-disk persistence. \\x1f (unit separator) avoids any plausible
    collision with characters appearing inside source or message."""
    return f"{source_norm}\x1f{message_norm}"


def _load_persisted_coalesce() -> dict[str, float]:
    """Best-effort load of the persisted coalesce dict. Returns {} on
    missing / unreadable / bad-JSON file. Never raises."""
    p = _coalesce_state_file()
    if not p.exists():
        return {}
    try:
        raw = p.read_text()
        data = json.loads(raw)
        if not isinstance(data, dict):
            return {}
        out: dict[str, float] = {}
        for k, v in data.items():
            try:
                out[str(k)] = float(v)
            except Exception:
                continue
        return out
    except Exception:
        return {}


def _save_persisted_coalesce(state: dict) -> None:
    """Atomic write of the coalesce dict via tmp+rename. Best-effort:
    swallows all errors so a write failure can never crash the drainer.
    Also opportunistically prunes entries older than
    `_COALESCE_PRUNE_MAX_AGE_S` so the file doesn't grow unbounded."""
    p = _coalesce_state_file()
    try:
        to_dump: dict[str, float] = {}
        now = time.time()
        for k, v in state.items():
            try:
                ts = float(v)
            except Exception:
                continue
            if (now - ts) > _COALESCE_PRUNE_MAX_AGE_S:
                continue
            if isinstance(k, tuple):
                ks = _str_key(*k)
            else:
                ks = str(k)
            to_dump[ks] = ts
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(to_dump))
        tmp.replace(p)
    except Exception:
        log.debug("coalesce-state: persist failed", exc_info=True)


# Module-level coalesce state. A dict keyed by NORMALIZED (source, message)
# tuples → last_fired_at. Tests pass their own dict via the coalesce_state
# kwarg for isolation; production reads/writes the persisted file at the
# COALESCE_STATE_FILE path.
_COALESCE_STATE: dict[tuple[str, str], float] = {}
# Hydrate the module-level state once at import so a restart inherits the
# pre-restart window. Failures are silently swallowed (file may not exist).
try:
    for _k, _v in _load_persisted_coalesce().items():
        if "\x1f" in _k:
            _src, _msg = _k.split("\x1f", 1)
            _COALESCE_STATE[(_src, _msg)] = _v
except Exception:
    pass

# Content-hash dedupe (observability only). Maps content hash → (last_ts, id).
# A *different* id whose hash matches a recent entry triggers a WARN log
# but does NOT block delivery. Catches "same news from two HA sensors".
CONTENT_HASH_OBSERVE_WINDOW_S = 300.0   # 5 minutes
_CONTENT_HASH_STATE: dict[str, tuple[float, str]] = {}


def _content_hash(source: str, message: str) -> str:
    """SHA-256 truncated to 16 hex chars over normalized source+message.
    Stable + collision-resistant enough for cross-source observability."""
    h = hashlib.sha256()
    h.update((source + "\n" + message).encode("utf-8", errors="replace"))
    return h.hexdigest()[:16]


def _normalize_source(source: str | None) -> str:
    """Case-fold + strip the source for coalesce-key comparison."""
    return (source or "").strip().lower()


def _normalize_message(message: str) -> str:
    """Strip leading/trailing whitespace. Conservative: we deliberately do
    NOT collapse internal whitespace so "Power on at 3" doesn't collide
    with "Power on at 30"."""
    return (message or "").strip()


def _hash_key(req: NotificationRequest) -> tuple[str, str]:
    """Coalesce key. Post-fix: NORMALIZED (source, message) — case-fold
    the source, strip whitespace from both sides. This catches the
    `"Doorbell"` vs `"Doorbell "` and `"HA:foo"` vs `"ha:foo"` cases
    that escaped pre-fix."""
    return (_normalize_source(req.source), _normalize_message(req.message))


# ---- M21 fix — log throttle for coalesce-skip ----------------------------
#
# Pre-fix: every coalesce-skip emitted a separate INFO line. A flood of
# 50 identical notifications produced 50 lines, even though they were
# correctly collapsed to 1 spoken message. Operators reported "looks like
# the notification is repeating" purely from the log shape.
#
# Post-fix: the first skip for a key always logs at INFO. Subsequent
# skips within `_LOG_THROTTLE_WINDOW_S` are counted; we re-log at INFO
# every Nth (1, 10, 100, 1000, …). Outside the window, the counter resets.
# The cumulative count is included in the throttled line so nothing is
# silently swallowed.

_LOG_THROTTLE_WINDOW_S = 10.0
_COALESCE_LOG_STATE: dict[tuple[str, str], tuple[float, int]] = {}


def _should_log_coalesce_skip(key: tuple[str, str], *,
                              now: float | None = None) -> tuple[bool, int]:
    """Return (should_log_at_info, cumulative_count_in_window).

    The first skip in a fresh window always logs. After that, every 10th,
    100th, 1000th, etc. logs at INFO; the rest get demoted to DEBUG. The
    window resets after `_LOG_THROTTLE_WINDOW_S` of inactivity for the key.
    """
    n = now if now is not None else time.time()
    prev = _COALESCE_LOG_STATE.get(key)
    if prev is None or (n - prev[0]) > _LOG_THROTTLE_WINDOW_S:
        _COALESCE_LOG_STATE[key] = (n, 1)
        return (True, 1)
    last_ts, count = prev
    count += 1
    _COALESCE_LOG_STATE[key] = (n, count)
    if count == 1:
        return (True, count)
    if count >= 10:
        threshold = 10
        while threshold * 10 <= count:
            threshold *= 10
        if count % threshold == 0:
            return (True, count)
    return (False, count)


# ---- M21 fix — per-id snooze list ---------------------------------------
#
# `/notify/snooze/{id}` and `/notify/snooze_all` write here. The drainer
# reads `snoozed_ids()` and filters them out of peek_due_for_announce.
# Snooze entries expire automatically (file is rewritten on every set).

NOTIFY_SNOOZE_FILE = _persistent_path(
    "REACHY_NOTIFY_SNOOZE_FILE", "notify-snooze.json"
)
DEFAULT_SNOOZE_S = 3600           # 1 hour
DEFAULT_SNOOZE_ALL_S = 1800       # 30 minutes


def _snooze_file() -> Path:
    """Indirection so tests can monkeypatch NOTIFY_SNOOZE_FILE."""
    return NOTIFY_SNOOZE_FILE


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
        tmp.write_text(json.dumps(m))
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
    q = notif_queue if notif_queue is not None else default_queue()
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
    from .queue import DesiresQueue
    from .schema import MotionDesire, MotionDesireContext

    notif_q = notif_queue if notif_queue is not None else default_queue()
    des_q = desires_queue if desires_queue is not None else DesiresQueue()
    state = coalesce_state if coalesce_state is not None else _COALESCE_STATE

    out = {
        "drained": 0,
        "skipped_coalesced": 0,
        "skipped_backpressure": 0,
        "errors": 0,
    }

    # Backpressure check: if the motor pipeline is already deep, skip this tick.
    try:
        depth = des_q.depth()
    except Exception:
        log.exception("drainer: desires_queue.depth() failed; assuming 0")
        depth = 0
    if depth >= backpressure_threshold:
        out["skipped_backpressure"] = 1
        log.info("drainer: skipping tick — desires depth=%d >= %d",
                 depth, backpressure_threshold)
        return out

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
    if quiet_mode_active(now):
        critical_items = [q for q in pending
                          if _is_critical(NotificationRequest.model_validate(q.request))]
        if not critical_items:
            log.info("drainer: quiet mode active, no critical items — "
                     "skipping tick (%d non-critical queued)", len(pending))
            return out
        # Drain ONLY the critical items, bypassing max_per_tick.
        for queued in critical_items:
            try:
                req = NotificationRequest.model_validate(queued.request)
            except Exception:
                log.exception("drainer: skipping malformed critical id=%s",
                              getattr(queued, "id", "?"))
                out["errors"] += 1
                continue
            classified = None
            try:
                pre = (req.data or {}).get("classified") if req.data else None
                if pre and isinstance(pre, dict):
                    classified = NotificationClassification.model_validate(pre)
                else:
                    classified = classify_notification(req)
            except Exception:
                log.exception("drainer: classify failed (quiet+critical)")
                classified = None
            if classified is None:
                classified = fallback_classification(req)
            try:
                built = _build_desire_from_notification(req, classified)
            except Exception:
                log.exception("drainer: build critical desire failed")
                out["errors"] += 1
                continue
            from .schema import MotionDesire as _MD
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
            try:
                notif_q.mark_delivered(queued.id)
                notif_q.mark_acknowledged(queued.id)
            except Exception:
                log.exception("drainer: mark critical delivered failed")
                out["errors"] += 1
            state[_hash_key(req)] = now
            try:
                _save_persisted_coalesce(state)
            except Exception:
                log.debug("drainer: persist coalesce failed", exc_info=True)
            out["drained"] += 1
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
            if not _is_critical(r):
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
            _CONTENT_HASH_STATE[chash] = (now, queued.id)
        except Exception:
            log.debug("drainer: content-hash observe failed", exc_info=True)

        # Classify (LLM, with fallback)
        classified = None
        try:
            # Honor a pre-classified payload in data.classified — avoids the LLM
            # call entirely when an upstream HA automation has done it for us.
            pre = (req.data or {}).get("classified") if req.data else None
            if pre and isinstance(pre, dict):
                classified = NotificationClassification.model_validate(pre)
            else:
                classified = classify_notification(req)
        except Exception:
            log.exception("drainer: classify_notification raised")
            classified = None

        if classified is None:
            classified = fallback_classification(req)

        # Build the desire(s). M20.7 — one notification may now yield TWO
        # desires (espeak intro + piper content). The rate cap below still
        # treats this as a single notification-unit; the desires queue
        # naturally serializes them.
        try:
            built = _build_desire_from_notification(req, classified)
        except Exception:
            log.exception("drainer: building MotionDesire failed for id=%s",
                          queued.id)
            out["errors"] += 1
            continue
        # Backwards compat: support single-desire returns from tests/legacy.
        from .schema import MotionDesire as _MD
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
        log.info("drainer: enqueued desire for notification id=%s "
                 "urgency=%s intent=%s silent=%s",
                 queued.id[:8] if isinstance(queued.id, str) else queued.id,
                 classified.urgency, classified.intent,
                 should_signal_silently(req, classified))

    return out


DEFAULT_CONTENT_ENGINE = "piper"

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
    for _q, req in items:
        urgency = (req.urgency or "medium")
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
    from .primitives import default_registry
    from .primitive_tags import primitives_for
    from .schema import MotionDesire, MotionDesireContext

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
    if batch_summary_llm_active():
        try:
            queued_only = [q for q, _r in items]
            llm_text = summarise_batch_with_llm(queued_only)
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
        prim = pool[0]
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
                                    classified: NotificationClassification):
    """Construct one or two MotionDesires from a classified notification.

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
    from .primitives import default_registry
    from .primitive_tags import primitives_for
    from .schema import MotionDesire, MotionDesireContext

    silent = should_signal_silently(req, classified)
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
        intro_prim = _pick_intro_primitive(req, reg)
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
            body_prim = pool[0]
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
        if interpret_mode_active():
            try:
                interpreted = interpret_notification_with_llm(req, classified)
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
        interruptible=(classified.urgency != "critical"),
        announce_text=announce_text,
        announce_voice=content_voice,
        announce_engine=content_engine,
        context=MotionDesireContext(
            last_user_utterance=None,
            tool_call_id=tool_call_id,
        ),
    )
    desires.append(content_desire)
    return desires
