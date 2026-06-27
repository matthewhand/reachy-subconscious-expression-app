"""Notification data models + shared constants.

Split out of the M20 god-module (M52 refactor) — PURE re-org, no behaviour
change. Holds the pydantic request/response schemas, the queued-item
dataclass, the urgency/intent/prosody/mood Literals, the intent→mood map,
and the M21 re-announce cap + exponential-backoff constants (shared by the
queue and the drainer).
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


log = logging.getLogger("notifications")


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


# A `critical` notification (fire/leak/safety) is deliberately exempt from the
# small MAX_REANNOUNCE_COUNT cap above — it must keep nagging until ACKed. But
# "until ACKed" was *unbounded*: an unACK'd critical re-fired every 540s forever
# and, because announce_count/burnedin persist and burned-in-but-unACK'd rows
# are never age-pruned, it replayed on every reboot (the "robot keeps repeating
# this morning's message" report). Bound it: a critical stops auto-re-firing
# once it has played CRITICAL_MAX_REANNOUNCE_COUNT times OR has been alive for
# CRITICAL_REANNOUNCE_TTL_S — whichever comes first. It still stays in pending
# and ACKable; only the auto-nag stops. Generous defaults (24 plays — hours of
# nagging on the 540s backoff — or 6h wall-clock) so a genuine emergency is
# never muted prematurely.
CRITICAL_MAX_REANNOUNCE_COUNT = int(
    os.environ.get("REACHY_CRITICAL_MAX_REANNOUNCE", "24"))
CRITICAL_REANNOUNCE_TTL_S = float(
    os.environ.get("REACHY_CRITICAL_REANNOUNCE_TTL_S", str(6 * 3600)))


def reannounce_exhausted(urgency: str, announce_count: int,
                         received_at: float | None, now: float) -> bool:
    """True iff a notification has spent its auto-re-announce budget and should
    burn in — stop auto-re-firing while staying in pending + ACKable.

    Non-critical: the small ``MAX_REANNOUNCE_COUNT`` cap (unchanged). Critical:
    a far more generous bound — a high finite play cap OR a wall-clock TTL from
    receipt — so a never-ACK'd emergency nags hard but does not repeat for days
    or replay across every reboot."""
    if urgency == "critical":
        if announce_count >= CRITICAL_MAX_REANNOUNCE_COUNT:
            return True
        if received_at is not None and (now - received_at) >= CRITICAL_REANNOUNCE_TTL_S:
            return True
        return False
    return announce_count >= MAX_REANNOUNCE_COUNT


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


_URGENCY_LIFECYCLE_RANK: dict[str, int] = {
    "low": 0, "medium": 1, "high": 2, "critical": 3,
}


def effective_urgency(request_urgency: str | None,
                      classified_urgency: str | None) -> str:
    """M24 QA 2026-06-10 (finding 5) — the urgency the LIFECYCLE keys off:
    the HIGHER-ranked of the explicit request urgency and the persisted
    announce-time classification. An LLM misclassification can never
    downgrade an explicit urgency; a request sent without one gains the
    full lifecycle (M21 nag schedule, quiet bypass, no auto-ACK) when the
    classifier rates it above the sender's silence. Unknown values are
    ignored; both missing → "medium" (the historical default).
    """
    req = request_urgency if request_urgency in _URGENCY_LIFECYCLE_RANK else None
    cls = classified_urgency if classified_urgency in _URGENCY_LIFECYCLE_RANK else None
    if req is None and cls is None:
        return "medium"
    if req is None:
        return cls  # type: ignore[return-value]
    if cls is None:
        return req
    return req if _URGENCY_LIFECYCLE_RANK[req] >= _URGENCY_LIFECYCLE_RANK[cls] else cls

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
