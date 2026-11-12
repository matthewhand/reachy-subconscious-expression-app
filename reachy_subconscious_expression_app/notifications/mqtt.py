"""M20.5 — HA-native MQTT for notification queueing.

When the robot is busy (LISTENING / SPEAKING / dancing), the
NotificationManager publishes the incoming notification to HA's MQTT
broker on `reachy/notify/pending/<id>` with retain=True. HA's
mqtt-discoverable receivers (companion app push, persistent notification
log, etc.) can route from there.

When the robot becomes idle, the subconscious subscribes to that same
topic, consumes pending notifications in order, and clears retain by
publishing an empty payload to the same topic.

Why MQTT instead of in-memory only:
  - Persists across robot restarts (HA broker is long-lived)
  - HA already runs the broker (no new infra)
  - Other HA-aware services can react to the same topic
  - Cross-device: if the user has two reachy minis, both see the same
    queue

Config (env vars):
  MQTT_HOST       broker host (unset = MQTT queue not used)
  MQTT_PORT       default 1883
  MQTT_USERNAME   optional
  MQTT_PASSWORD   optional
  MQTT_BASE_TOPIC default 'reachy/notify'

Mocked in tests via paho.mqtt.client.Client; integration with a live
HA broker is deferred to the user (we don't have a broker on this Pi
to test against).
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import asdict
from pathlib import Path
from typing import Callable
from uuid import uuid4

from . import NotificationRequest, QueuedNotification
from .models import effective_urgency


log = logging.getLogger("notifications.mqtt")


# ---- config -------------------------------------------------------------


def mqtt_host() -> str:
    return (os.environ.get("MQTT_HOST") or "").strip()


def mqtt_port() -> int:
    return int(os.environ.get("MQTT_PORT", "1883"))


def mqtt_username() -> str | None:
    return os.environ.get("MQTT_USERNAME") or None


def mqtt_password() -> str | None:
    return os.environ.get("MQTT_PASSWORD") or None


def mqtt_base_topic() -> str:
    return os.environ.get("MQTT_BASE_TOPIC", "reachy/notify")


# ---- queue --------------------------------------------------------------


class MQTTNotificationQueue:
    """Same interface as NotificationQueue but backed by HA MQTT.

    Topics:
      <base>/pending/<id>     — retained payload for each pending notif
      <base>/delivered/<id>   — log of delivered (non-retained)

    On connect, subscribes to <base>/pending/+ and rebuilds the local
    pending map from retained messages. Enqueue publishes retained;
    mark_delivered publishes empty (clears retain) + a delivered log.
    """

    def __init__(self, *, client_factory: Callable | None = None,
                 connect: bool = True):
        try:
            import paho.mqtt.client as mqtt
        except ImportError as e:
            raise RuntimeError(f"paho-mqtt not installed: {e}") from e

        self._mqtt = mqtt
        self._base = mqtt_base_topic()
        self._lock = threading.Lock()
        self._pending: dict[str, QueuedNotification] = {}
        self._connected = False
        self._client_factory = client_factory or mqtt.Client
        self._client = self._client_factory(client_id=f"reachy-notify-{os.getpid()}")
        self._client.on_connect = self._on_connect
        self._client.on_message = self._on_message
        self._client.on_disconnect = self._on_disconnect
        u, p = mqtt_username(), mqtt_password()
        if u:
            self._client.username_pw_set(u, p or "")
        if connect:
            self.connect()

    # ---- lifecycle -------------------------------------------------------

    def connect(self, timeout_s: float = 5.0) -> bool:
        host = mqtt_host()
        if not host:
            log.info("MQTT host not configured; skip")
            return False
        try:
            self._client.connect(host, mqtt_port(), keepalive=60)
            self._client.loop_start()
        except Exception as e:
            log.warning("MQTT connect failed: %s", e)
            return False
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self._connected:
                return True
            time.sleep(0.05)
        log.warning("MQTT connect timed out")
        return False

    def disconnect(self) -> None:
        try:
            self._client.loop_stop()
            self._client.disconnect()
        except Exception:
            pass
        self._connected = False

    # ---- paho callbacks -------------------------------------------------

    def _on_connect(self, client, userdata, flags, rc, properties=None):
        if rc != 0:
            log.warning("MQTT connect rc=%s", rc)
            return
        self._connected = True
        # Subscribe to the retained pending topic to rebuild local state
        client.subscribe(f"{self._base}/pending/+", qos=1)
        log.info("MQTT connected; subscribed to %s/pending/+", self._base)

    def _on_disconnect(self, client, userdata, rc, properties=None):
        """paho fires this on broker drop. Mark ourselves disconnected so
        callers can detect + alert. paho's auto-reconnect (loop_start)
        will fire _on_connect again when the link comes back."""
        self._connected = False
        if rc != 0:
            log.warning("MQTT disconnected unexpectedly rc=%s", rc)
        else:
            log.info("MQTT disconnected cleanly")

    def _on_message(self, client, userdata, msg):
        # Topic shape: <base>/pending/<id>
        parts = msg.topic.split("/")
        if len(parts) < 2 or parts[-2] != "pending":
            return
        notification_id = parts[-1]
        payload = msg.payload.decode("utf-8", errors="replace") if msg.payload else ""
        with self._lock:
            if not payload:
                # Empty payload clears retain → mark delivered locally
                self._pending.pop(notification_id, None)
                return
            try:
                data = json.loads(payload)
                self._pending[notification_id] = QueuedNotification(**data)
            except Exception as e:
                log.warning("bad MQTT payload on %s: %s", msg.topic, e)

    # ---- queue API mirrors NotificationQueue ----------------------------

    def enqueue(self, req: NotificationRequest, *,
                source: str | None = None) -> QueuedNotification:
        item = QueuedNotification(
            id=str(uuid4()),
            received_at=time.time(),
            request={**req.model_dump(), "source": source or req.source or "mqtt"},
        )
        topic = f"{self._base}/pending/{item.id}"
        payload = json.dumps(asdict(item))
        self._client.publish(topic, payload=payload, qos=1, retain=True)
        with self._lock:
            self._pending[item.id] = item
        log.info("MQTT enqueued id=%s on %s", item.id[:8], topic)
        return item

    def peek_undelivered(self) -> list[QueuedNotification]:
        with self._lock:
            return sorted(self._pending.values(), key=lambda i: i.received_at)

    def mark_delivered(self, notification_id: str) -> bool:
        """Mark delivered + increment announce_count + auto-ACK low/medium.
        Parity with the JSONL queue's mark_delivered (M21).

        M21 fix (2026-05-17) — flips `burnedin` when announce_count hits
        the MAX_REANNOUNCE_COUNT cap; preserves idempotency for already-
        acked items (returns False without mutation) so legacy callers
        keep working."""
        from . import MAX_REANNOUNCE_COUNT
        with self._lock:
            item = self._pending.get(notification_id)
            if item is None:
                return False
            was_delivered = bool(item.delivered)
            if was_delivered and item.acknowledged:
                # Already done — no-op for parity with the JSONL queue.
                return False
            item.delivered = True
            item.delivered_at = time.time()
            item.announce_count = (item.announce_count or 0) + 1
            cls_d = item.classified if isinstance(item.classified, dict) else None
            urgency = effective_urgency(
                (item.request or {}).get("urgency"),
                (cls_d or {}).get("urgency"),
            )
            # M21 fix carve-out: `critical` urgency (smoke/leak/safety) MUST
            # keep nagging until explicit ACK — never burns in. JSONL parity.
            if urgency != "critical" and item.announce_count >= MAX_REANNOUNCE_COUNT:
                item.burnedin = True
            # M21 — low/medium auto-ACK at delivery; high/critical need explicit ACK
            auto_ack = (not was_delivered) and urgency in ("low", "medium")
            if auto_ack:
                item.acknowledged = True
                item.acknowledged_at = item.delivered_at
                # Fully done → drop from pending + clear retain
                self._pending.pop(notification_id, None)

        if auto_ack:
            self._client.publish(f"{self._base}/pending/{notification_id}",
                                  payload=b"", qos=1, retain=True)
        else:
            # Re-publish with updated state so peers see the new delivered/announce_count
            self._client.publish(f"{self._base}/pending/{notification_id}",
                                  payload=json.dumps(asdict(item)),
                                  qos=1, retain=True)
        self._client.publish(f"{self._base}/delivered/{notification_id}",
                              payload=json.dumps(asdict(item)),
                              qos=1, retain=False)
        log.info("MQTT delivered id=%s (auto_ack=%s announce_count=%d)",
                 notification_id[:8], auto_ack, item.announce_count)
        return True

    def mark_acknowledged(self, notification_id: str) -> bool:
        """M21 — explicit ACK for urgent (high/critical) notifications.
        Required for parity with the JSONL queue — /notify/ack calls this."""
        with self._lock:
            item = self._pending.pop(notification_id, None)
            if item is None:
                return False
            item.acknowledged = True
            item.acknowledged_at = time.time()
        # Clear the retain + log the ack
        self._client.publish(f"{self._base}/pending/{notification_id}",
                              payload=b"", qos=1, retain=True)
        self._client.publish(f"{self._base}/acked/{notification_id}",
                              payload=json.dumps(asdict(item)),
                              qos=1, retain=False)
        log.info("MQTT acknowledged id=%s", notification_id[:8])
        return True

    def peek_due_for_announce(self):
        """M21 — return items the subconscious should still announce:
        pending OR (delivered urgent unacked). Parity with JSONL queue.

        M21 fix (2026-05-17) — skip `burnedin` items (hit the re-announce
        cap) and snoozed ids."""
        from . import snoozed_ids
        snoozed = snoozed_ids()
        with self._lock:
            due = []
            for item in self._pending.values():
                if item.id in snoozed:
                    continue
                if getattr(item, "burnedin", False):
                    continue
                if not item.delivered:
                    due.append(item)
                    continue
                if item.acknowledged:
                    continue
                cls_d = item.classified if isinstance(item.classified, dict) else None
                urgency = effective_urgency(
                    (item.request or {}).get("urgency"),
                    (cls_d or {}).get("urgency"),
                )
                if urgency in ("high", "critical"):
                    due.append(item)
            due.sort(key=lambda i: i.received_at)
            return due

    def stats(self) -> dict:
        with self._lock:
            return {"total": len(self._pending), "pending": len(self._pending),
                    "delivered": 0}  # MQTT-backed: delivered ones are gone from pending
