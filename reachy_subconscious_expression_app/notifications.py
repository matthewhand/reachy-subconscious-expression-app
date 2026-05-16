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

import json
import logging
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field


log = logging.getLogger("notifications")

DEFAULT_QUEUE_PATH = Path("/tmp/reachy-notifications.jsonl")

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


class NotificationClassification(BaseModel):
    """Schema the expression LLM (or a hand override) fills in."""
    model_config = ConfigDict(extra="forbid")
    urgency: Urgency
    intent: NotifyIntent
    spoken_announcement: str = Field(min_length=1, max_length=240)
    prosody: Prosody = "calm"


@dataclass
class QueuedNotification:
    id: str
    received_at: float
    request: dict     # raw NotificationRequest dict
    classified: dict | None = None  # NotificationClassification dict; filled at announce time
    delivered: bool = False
    delivered_at: float | None = None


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
                 "delivered", "delivered_at"}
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
        """Mark a notification delivered. Rewrites the file."""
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
                if d.get("id") == notification_id and not d.get("delivered"):
                    d["delivered"] = True
                    d["delivered_at"] = time.time()
                    changed = True
                rewritten.append(json.dumps(d))
            self.path.write_text("\n".join(rewritten) + "\n")
        return changed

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


# Singleton for the running app
_DEFAULT_QUEUE: NotificationQueue | None = None


def default_queue() -> NotificationQueue:
    global _DEFAULT_QUEUE
    if _DEFAULT_QUEUE is None:
        _DEFAULT_QUEUE = NotificationQueue()
    return _DEFAULT_QUEUE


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
        return client.chat.completions.create(
            model=chosen_model,
            response_model=NotificationClassification,
            messages=[
                {"role": "system",
                 "content":
                    "Classify household notifications for a Reachy Mini robot.\n"
                    "spoken_announcement: what the robot says aloud — be brief, "
                    "natural, in second person. Max 80 chars when possible."},
                {"role": "user", "content": user_msg},
            ],
            max_retries=2,
        )
    except Exception as e:
        log.warning("notification classify failed: %s", e)
        return None


def fallback_classification(req: NotificationRequest) -> NotificationClassification:
    """When the LLM is unavailable, build a sensible default."""
    text = req.message
    if req.title:
        text = f"{req.title}. {req.message}"
    urgency: Urgency = req.urgency or "medium"
    return NotificationClassification(
        urgency=urgency,
        intent="alert" if urgency in ("high", "critical") else "inform",
        spoken_announcement=text[:240],
        prosody="serious" if urgency == "critical" else "calm",
    )
