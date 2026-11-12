"""M21.5 — silent-signaling helpers + conv-thread pre-prompt + the
LLM-unavailable fallback classification.

Split out of the M20 god-module (M52 refactor) — PURE re-org, no behaviour
change. `PRE_PROMPT_FILE` is re-exported on the package; the read sites use
`path or _pkg().PRE_PROMPT_FILE` so the existing
`monkeypatch.setattr(notif_mod, "PRE_PROMPT_FILE", p)` tests keep working.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from .models import (
    NotificationClassification,
    NotificationRequest,
    NotifyIntent,
    Urgency,
    _mood_for_intent,
    effective_urgency,
)
from ..core.state_paths import persistent_path as _persistent_path


SILENT_URGENCIES = {"low", "medium"}
URGENT_URGENCIES = {"high", "critical"}


def _pkg():
    """Lazy package handle so `monkeypatch.setattr(notif_mod,
    "PRE_PROMPT_FILE", p)` is observed at call time."""
    import reachy_subconscious_expression_app.notifications as _n
    return _n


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
    urgency = effective_urgency(
        req.urgency,
        classified.urgency if classified else None,
    )
    return urgency in SILENT_URGENCIES


def is_urgent(req: NotificationRequest | None = None,
              classified: NotificationClassification | None = None,
              *,
              request_urgency: str | None = None,
              classified_urgency: str | None = None) -> bool:
    """High/critical must stand + speak at max volume."""
    ru = request_urgency
    cu = classified_urgency
    if req is not None:
        ru = ru if ru is not None else req.urgency
    if classified is not None:
        cu = cu if cu is not None else classified.urgency
    return effective_urgency(ru, cu) in URGENT_URGENCIES


def queued_is_urgent(item) -> bool:
    """Urgent predicate for a ``QueuedNotification`` (request is a dict)."""
    req = getattr(item, "request", None) or {}
    cls = getattr(item, "classified", None) or {}
    if not isinstance(req, dict):
        req = {}
    if not isinstance(cls, dict):
        cls = {}
    return is_urgent(
        request_urgency=req.get("urgency"),
        classified_urgency=cls.get("urgency"),
    )


def peek_has_urgent(queue=None) -> bool:
    """True if the notify queue has a high/critical item still due."""
    try:
        from .nqueue import default_queue
        q = queue if queue is not None else default_queue()
        for item in q.peek_due_for_announce():
            if queued_is_urgent(item):
                return True
    except Exception:
        return False
    return False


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
    p = path or getattr(_pkg(), "PRE_PROMPT_FILE", PRE_PROMPT_FILE)
    p.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "ts": time.time(),
        "message": req.message,
        "title": req.title,
        "urgency": effective_urgency(req.urgency, classified.urgency if classified else None),
        "intent": (classified.intent if classified else None) or "inform",
        "source": req.source,
    }
    with p.open("a") as f:
        f.write(json.dumps(entry) + "\n")


def consume_pre_prompt(path: Path | None = None) -> list[dict]:
    """Conv-thread calls this at start. Returns the list of pending
    entries + clears the file (one-shot delivery)."""
    p = path or getattr(_pkg(), "PRE_PROMPT_FILE", PRE_PROMPT_FILE)
    if not p.exists():
        return []
    # M24 QA 2026-06-10 (finding 3): rename FIRST, then read the renamed
    # snapshot. The old read-then-unlink had a TOCTOU hole: the drainer
    # (other process) could append an entry between the read and the unlink
    # and that low/medium notification's only delivery channel was deleted
    # unread. After the atomic rename, concurrent appends recreate a fresh
    # file that survives for the next consume.
    snap = p.with_suffix(p.suffix + ".consuming")
    try:
        p.replace(snap)
    except FileNotFoundError:
        return []
    except Exception:
        return []
    rows: list[dict] = []
    for line in snap.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except Exception:
            continue
    try:
        snap.unlink()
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
