"""M20.14 — generic MQTT event-bus SUBSCRIBER (inbound side).

The M20.5 work (`notifications_mqtt.py`) added the OUTBOUND side: a queue
*backend* that publishes pending notifications to an MQTT broker. This
module is the symmetric INBOUND side — a background subscriber that turns
*configurable* MQTT topics into `NotificationRequest`s and enqueues them
through the SAME path any `/notify` POST uses (`default_queue().enqueue`).

MQTT is a first-class GENERIC event channel here, not an HA-specific hack.
Home Assistant is simply the first example adapter (`ha_state`); the same
machinery carries any broker traffic (`raw_json`, `plain_text`, or a
caller-registered adapter).

How a message becomes a notification
------------------------------------
1. The subscriber connects to a broker and subscribes to each configured
   `topic_pattern`.
2. An arriving `(topic, payload)` is matched to its adapter via the
   topic->adapter table built from `REACHY_MQTT_SUB_TOPICS`.
3. The adapter (a callable in `ADAPTERS`) maps `(topic, payload)` to a
   `NotificationRequest` — or returns `None` to drop the message.
4. A per-source throttle suppresses repeats of the same `source` inside
   the throttle window (default 1 announce / 5 min per source).
5. Survivors are enqueued via `default_queue().enqueue(req, source=...)`.

Design constraints (mirrors `auto_quiet.py` / `notifications_mqtt.py`):
  * Best-effort. Connection failure logs + retries on paho's auto-
    reconnect; an adapter raising is caught and dropped. NOTHING here
    may crash the subconscious motor loop.
  * Default behaviour unchanged. With no `REACHY_MQTT_SUB_TOPICS` set,
    `spawn_default_subscriber()` returns None and no thread is started.
  * paho-agnostic via an injectable `client_factory` so tests use a fake
    and the real paho client is plugged in production.

Config (env vars)
-----------------
  REACHY_MQTT_SUB_HOST      broker host (default: MQTT_HOST from M20.5;
                            unset = subscriber not started)
  REACHY_MQTT_SUB_PORT      broker port (default: MQTT_PORT, then 1883)
  REACHY_MQTT_SUB_USERNAME  optional (default: MQTT_USERNAME)
  REACHY_MQTT_SUB_PASSWORD  optional (default: MQTT_PASSWORD)
  REACHY_MQTT_SUB_TOPICS    CSV of `topic_pattern=adapter_name` entries,
                            e.g.
                            "homeassistant/+/+/state=ha_state,reachy/raw=raw_json"
                            A bare `topic_pattern` (no `=adapter`) defaults
                            to the `plain_text` adapter. Empty/unset → the
                            subscriber is NOT started.
  REACHY_MQTT_SUB_THROTTLE_S  per-source min seconds between announces
                            (default 300 = 5 min). 0 disables throttling.

paho is installed (2.1.0) on this Pi, but kept behind a lazy import +
injectable factory so the import-time happy path and the test suite never
need a broker.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections import deque
from typing import Callable, Deque

from . import NotificationRequest

log = logging.getLogger("notifications.mqtt.sub")


# ---- config -------------------------------------------------------------
#
# Each REACHY_MQTT_SUB_* falls back to the matching M20.5 MQTT_* env so an
# operator who already configured the outbound queue gets the subscriber
# pointed at the same broker for free. The SUB_-prefixed var always wins
# when set, so the two sides can target different brokers if desired.


def sub_host() -> str:
    return (
        (os.environ.get("REACHY_MQTT_SUB_HOST") or "").strip()
        or (os.environ.get("MQTT_HOST") or "").strip()
    )


def sub_port() -> int:
    raw = os.environ.get("REACHY_MQTT_SUB_PORT") or os.environ.get("MQTT_PORT") or "1883"
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 1883


def sub_username() -> str | None:
    return (
        os.environ.get("REACHY_MQTT_SUB_USERNAME")
        or os.environ.get("MQTT_USERNAME")
        or None
    )


def sub_password() -> str | None:
    return (
        os.environ.get("REACHY_MQTT_SUB_PASSWORD")
        or os.environ.get("MQTT_PASSWORD")
        or None
    )


DEFAULT_THROTTLE_S = 300.0  # 1 announce / 5 min per source


def sub_throttle_s() -> float:
    raw = os.environ.get("REACHY_MQTT_SUB_THROTTLE_S")
    if raw is None or raw.strip() == "":
        return DEFAULT_THROTTLE_S
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return DEFAULT_THROTTLE_S


def parse_topic_map(raw: str | None) -> dict[str, str]:
    """Parse `REACHY_MQTT_SUB_TOPICS` into an ordered `{topic: adapter}` map.

    Format: CSV of `topic_pattern=adapter_name`. A bare `topic_pattern`
    (no `=`) defaults to `plain_text`. Whitespace around entries, topics,
    and adapter names is stripped. Empty/blank entries are skipped.

    Insertion order is preserved (dict in 3.7+) so first-match dispatch is
    deterministic — relevant when two configured patterns could both match
    one concrete topic.
    """
    out: dict[str, str] = {}
    if not raw:
        return out
    for chunk in raw.split(","):
        entry = chunk.strip()
        if not entry:
            continue
        if "=" in entry:
            topic, adapter = entry.split("=", 1)
            topic = topic.strip()
            adapter = adapter.strip() or "plain_text"
        else:
            topic, adapter = entry, "plain_text"
        if topic:
            out[topic] = adapter
    return out


# ---- MQTT topic matching ------------------------------------------------


def topic_matches(pattern: str, topic: str) -> bool:
    """MQTT topic-filter match supporting `+` (single level) and `#`
    (multi-level, terminal only). Pure string logic — no paho dependency,
    so adapters/tests can resolve a concrete topic to its pattern without a
    broker.

    Examples:
      homeassistant/+/+/state  matches homeassistant/binary_sensor/door/state
      reachy/#                 matches reachy/raw  and reachy/a/b/c
      sensors/+/temp           matches sensors/kitchen/temp
    """
    if pattern == topic:
        return True
    p_levels = pattern.split("/")
    t_levels = topic.split("/")
    for i, p in enumerate(p_levels):
        if p == "#":
            # `#` is valid only as the final level; matches the rest.
            return i == len(p_levels) - 1
        if i >= len(t_levels):
            return False
        if p == "+":
            continue
        if p != t_levels[i]:
            return False
    # All pattern levels consumed — match iff the topic had no extra levels.
    return len(p_levels) == len(t_levels)


# ---- built-in adapters --------------------------------------------------
#
# An adapter is `Callable[[str, str], NotificationRequest | None]` taking the
# concrete `(topic, payload)` and returning a NotificationRequest to enqueue
# or `None` to drop the message. Adapters MUST NOT raise for routine bad
# input — return None instead; the dispatcher additionally wraps every call
# in try/except as defence-in-depth.

Adapter = Callable[[str, str], "NotificationRequest | None"]


# device_class → urgency for the HA adapter. Anything not listed lands on
# the `_HA_DEFAULT_URGENCY` floor. Safety classes (smoke/gas/CO) are
# critical so they bypass quiet mode downstream (see notifications._is_critical).
_HA_DEVICE_CLASS_URGENCY: dict[str, str] = {
    "smoke": "critical",
    "gas": "critical",
    "carbon_monoxide": "critical",
    "safety": "critical",
    "moisture": "high",      # leak sensor
    "problem": "high",
    "tamper": "high",
    "door": "medium",
    "window": "medium",
    "garage_door": "medium",
    "lock": "medium",
    "motion": "low",
    "occupancy": "low",
    "presence": "low",
    "battery": "low",
    "connectivity": "low",
}
_HA_DEFAULT_URGENCY = "medium"


def _ha_friendly_name(topic: str, attrs: dict | None) -> str:
    """Best spoken label for an HA entity. Prefers a `friendly_name`
    attribute; else derives one from the topic's object_id by replacing
    underscores with spaces."""
    if attrs:
        fn = attrs.get("friendly_name")
        if isinstance(fn, str) and fn.strip():
            return fn.strip()
    # homeassistant/<component>/<object_id>/state → object_id
    parts = topic.split("/")
    object_id = parts[-2] if len(parts) >= 2 else topic
    return object_id.replace("_", " ").strip() or object_id


def adapter_ha_state(topic: str, payload: str) -> "NotificationRequest | None":
    """`ha_state` — Home Assistant entity-state events.

    Topic shape (HA MQTT statestream default):
        homeassistant/<component>/<object_id>/state

    Payload may be either the bare state string (`"on"`) OR a JSON object
    carrying `{state, attributes:{friendly_name, device_class, ...}}` —
    statestream can be configured to publish attributes on the same topic
    or sibling topics; we accept both shapes.

    Maps:
      urgency  ← device_class via `_HA_DEVICE_CLASS_URGENCY`
      message  ← "<friendly_name> is <new state>"
      source   ← "ha:<component>.<object_id>" (lines up with M20.7
                  `_intro_label` / INTRO_ATTENTION_POOL `ha` prefix)
    """
    parts = topic.split("/")
    # Need at least <root>/<component>/<object_id>/<...>
    if len(parts) < 3:
        return None
    component = parts[1]
    object_id = parts[-2] if parts[-1] == "state" else parts[-1]

    state: str
    attrs: dict | None = None
    raw = (payload or "").strip()
    if raw[:1] in ("{", "["):
        try:
            obj = json.loads(raw)
        except Exception:
            obj = None
        if isinstance(obj, dict):
            state = str(obj.get("state", "")).strip()
            a = obj.get("attributes")
            attrs = a if isinstance(a, dict) else None
        else:
            state = raw
    else:
        state = raw

    if not state:
        # Empty / unavailable state — nothing worth announcing.
        return None

    device_class = None
    if attrs:
        dc = attrs.get("device_class")
        if isinstance(dc, str):
            device_class = dc.strip().lower()
    urgency = _HA_DEVICE_CLASS_URGENCY.get(device_class or "", _HA_DEFAULT_URGENCY)

    label = _ha_friendly_name(topic, attrs)
    message = f"{label} is {state}"
    source = f"ha:{component}.{object_id}"
    return NotificationRequest(message=message, urgency=urgency, source=source)


def adapter_raw_json(topic: str, payload: str) -> "NotificationRequest | None":
    """`raw_json` — the payload already IS a NotificationRequest JSON.

    Validates it through the Pydantic model (so garbage / missing `message`
    is rejected → None → dropped). On success, stamps `source` from the
    topic when the payload didn't carry one, so downstream throttling +
    intro-pooling have something to key on.
    """
    raw = (payload or "").strip()
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except Exception:
        log.warning("raw_json adapter: payload on %s is not valid JSON", topic)
        return None
    if not isinstance(data, dict):
        log.warning("raw_json adapter: payload on %s is not a JSON object", topic)
        return None
    try:
        req = NotificationRequest.model_validate(data)
    except Exception as e:
        log.warning("raw_json adapter: payload on %s failed validation: %s", topic, e)
        return None
    if not req.source:
        req = req.model_copy(update={"source": f"mqtt:{topic}"})
    return req


def adapter_plain_text(topic: str, payload: str) -> "NotificationRequest | None":
    """`plain_text` — the entire payload becomes the message; source from
    the topic. Empty payloads are dropped (nothing to say)."""
    msg = (payload or "").strip()
    if not msg:
        return None
    return NotificationRequest(message=msg, source=f"mqtt:{topic}")


# The pluggable registry. Extend it by assigning a new key, e.g.
#   from reachy_subconscious_expression_app.notifications_mqtt_sub import ADAPTERS
#   ADAPTERS["my_sensor"] = my_callable
# `register_adapter()` is the friendlier front door (validates the name).
ADAPTERS: dict[str, Adapter] = {
    "ha_state": adapter_ha_state,
    "raw_json": adapter_raw_json,
    "plain_text": adapter_plain_text,
}


def register_adapter(name: str, fn: Adapter, *, overwrite: bool = False) -> None:
    """Register a custom `(topic, payload) -> NotificationRequest | None`
    adapter under `name`. Refuses to clobber an existing name unless
    `overwrite=True` (guards against a typo silently shadowing a built-in)."""
    if not name:
        raise ValueError("adapter name must be non-empty")
    if name in ADAPTERS and not overwrite:
        raise ValueError(f"adapter {name!r} already registered (pass overwrite=True)")
    ADAPTERS[name] = fn


# ---- per-source throttle ------------------------------------------------


class _SourceThrottle:
    """Tracks the last-announce time per source; suppresses a repeat inside
    `window_s`. Thread-safe (the paho network thread fires callbacks). A
    `window_s <= 0` disables throttling entirely."""

    def __init__(self, window_s: float) -> None:
        self.window_s = window_s
        self._last: dict[str, float] = {}
        self._lock = threading.Lock()

    def allow(self, source: str, now: float | None = None) -> bool:
        """Return True if `source` may announce now (and record it). False
        if a previous announce is still inside the window."""
        if self.window_s <= 0:
            return True
        t = now if now is not None else time.monotonic()
        with self._lock:
            last = self._last.get(source)
            if last is not None and (t - last) < self.window_s:
                return False
            self._last[source] = t
            return True


# ---- the subscriber -----------------------------------------------------


class MQTTSubscriber:
    """Background thread that turns configured MQTT topics into
    NotificationRequests and enqueues them via the standard notification
    path.

    Tests drive `dispatch(topic, payload)` directly (no broker) and inspect
    the injected `enqueue_fn`; production wires `.start()` which connects a
    real paho client whose `on_message` calls `dispatch`.
    """

    # Bounded ring of recent events per pattern for the /mqtt/status surface.
    _RECENT_PER_TOPIC = 5

    def __init__(
        self,
        topic_map: dict[str, str] | None = None,
        *,
        enqueue_fn: Callable[..., object] | None = None,
        throttle_s: float | None = None,
        client_factory: Callable | None = None,
        host: str | None = None,
        port: int | None = None,
    ) -> None:
        self.topic_map = dict(
            topic_map if topic_map is not None
            else parse_topic_map(os.environ.get("REACHY_MQTT_SUB_TOPICS"))
        )
        self._enqueue_fn = enqueue_fn  # resolved lazily if None (default_queue)
        self.throttle = _SourceThrottle(
            throttle_s if throttle_s is not None else sub_throttle_s()
        )
        self._client_factory = client_factory
        self._host = host if host is not None else sub_host()
        self._port = port if port is not None else sub_port()

        self._client = None
        self._connected = False
        self._stop = threading.Event()

        # Observability counters + recent-event rings (for /mqtt/status).
        self._counts: dict[str, int] = {
            "received": 0, "enqueued": 0, "dropped": 0,
            "throttled": 0, "no_adapter": 0,
        }
        self._recent: dict[str, Deque[dict]] = {
            pat: deque(maxlen=self._RECENT_PER_TOPIC) for pat in self.topic_map
        }
        self._stats_lock = threading.Lock()

    # ---- enqueue indirection -------------------------------------------

    def _enqueue(self, req: NotificationRequest):
        """Send a built NotificationRequest down the SAME path /notify uses.

        Defaults to `default_queue().enqueue` (the env-aware JSONL/MQTT
        picker) but accepts an injected `enqueue_fn` for tests. We pass
        `source=req.source` explicitly so the queue records the adapter's
        source rather than its own "rest"/"mqtt" default."""
        if self._enqueue_fn is not None:
            return self._enqueue_fn(req, source=req.source)
        from . import default_queue
        return default_queue().enqueue(req, source=req.source)

    # ---- dispatch (the testable core) ----------------------------------

    def _adapter_for(self, topic: str) -> tuple[str | None, Adapter | None]:
        """First configured pattern (in insertion order) whose filter
        matches `topic`, plus its adapter callable. (None, None) if no
        pattern matches or the named adapter is unknown."""
        for pattern, adapter_name in self.topic_map.items():
            if topic_matches(pattern, topic):
                return pattern, ADAPTERS.get(adapter_name)
        return None, None

    def dispatch(self, topic: str, payload: str) -> object | None:
        """Resolve `topic` → adapter → NotificationRequest, throttle, and
        enqueue. Returns the enqueued item (whatever `enqueue` returns) on
        success, else None (unmatched / dropped / throttled / error).

        Never raises — every failure mode logs + returns None so a broken
        adapter or malformed payload can't take down the network thread."""
        with self._stats_lock:
            self._counts["received"] += 1

        pattern, adapter = self._adapter_for(topic)
        if adapter is None:
            # Either no pattern matched or the configured adapter name is
            # unknown. Drop safely.
            with self._stats_lock:
                self._counts["no_adapter"] += 1
            log.debug("mqtt-sub: no adapter for topic %r — dropped", topic)
            self._record(pattern, topic, payload, outcome="no_adapter")
            return None

        try:
            req = adapter(topic, payload)
        except Exception:
            log.exception("mqtt-sub: adapter raised on %r — dropped", topic)
            with self._stats_lock:
                self._counts["dropped"] += 1
            self._record(pattern, topic, payload, outcome="error")
            return None

        if req is None:
            with self._stats_lock:
                self._counts["dropped"] += 1
            self._record(pattern, topic, payload, outcome="dropped")
            return None

        source = req.source or f"mqtt:{topic}"
        if not self.throttle.allow(source):
            with self._stats_lock:
                self._counts["throttled"] += 1
            log.debug("mqtt-sub: throttled source=%s (topic %r)", source, topic)
            self._record(pattern, topic, payload, outcome="throttled",
                         message=req.message)
            return None

        try:
            item = self._enqueue(req)
        except Exception:
            log.exception("mqtt-sub: enqueue failed for topic %r", topic)
            with self._stats_lock:
                self._counts["dropped"] += 1
            self._record(pattern, topic, payload, outcome="error",
                         message=req.message)
            return None

        with self._stats_lock:
            self._counts["enqueued"] += 1
        self._record(pattern, topic, payload, outcome="enqueued",
                     message=req.message)
        log.info("mqtt-sub: enqueued from %r source=%s msg=%r",
                 topic, source, req.message[:60])
        return item

    def _record(self, pattern: str | None, topic: str, payload: str,
                *, outcome: str, message: str | None = None) -> None:
        """Append a bounded recent-event row for /mqtt/status. Keyed by the
        matched pattern; unmatched events are bucketed under '(unmatched)'."""
        key = pattern or "(unmatched)"
        row = {
            "ts": time.time(),
            "topic": topic,
            "outcome": outcome,
            "payload": (payload or "")[:120],
        }
        if message is not None:
            row["message"] = message[:120]
        with self._stats_lock:
            ring = self._recent.get(key)
            if ring is None:
                ring = deque(maxlen=self._RECENT_PER_TOPIC)
                self._recent[key] = ring
            ring.append(row)

    # ---- status snapshot (for the WebUI surface) -----------------------

    def status(self) -> dict:
        """Read-only snapshot for GET /mqtt/status: configured topics,
        per-source throttle window, counters, and the last few events per
        pattern. Safe to call from another thread."""
        with self._stats_lock:
            counts = dict(self._counts)
            recent = {k: list(v) for k, v in self._recent.items()}
        return {
            "connected": self._connected,
            "host": self._host,
            "port": self._port,
            "throttle_s": self.throttle.window_s,
            "topics": [
                {"pattern": pat, "adapter": adapter}
                for pat, adapter in self.topic_map.items()
            ],
            "adapters_available": sorted(ADAPTERS.keys()),
            "counts": counts,
            "recent": recent,
        }

    # ---- paho wiring ---------------------------------------------------

    def _make_client(self):
        if self._client_factory is not None:
            return self._client_factory(client_id=f"reachy-sub-{os.getpid()}")
        import paho.mqtt.client as mqtt
        return mqtt.Client(client_id=f"reachy-sub-{os.getpid()}")

    def _on_connect(self, client, userdata, flags, rc, properties=None):
        if rc != 0:
            log.warning("mqtt-sub: connect rc=%s", rc)
            return
        self._connected = True
        for pattern in self.topic_map:
            try:
                client.subscribe(pattern, qos=1)
            except Exception:
                log.exception("mqtt-sub: subscribe to %r failed", pattern)
        log.info("mqtt-sub: connected; subscribed to %d topic(s)",
                 len(self.topic_map))

    def _on_disconnect(self, client, userdata, rc, properties=None):
        self._connected = False
        if rc != 0:
            log.warning("mqtt-sub: disconnected unexpectedly rc=%s "
                        "(paho will auto-reconnect)", rc)
        else:
            log.info("mqtt-sub: disconnected cleanly")

    def _on_message(self, client, userdata, msg):
        try:
            payload = (
                msg.payload.decode("utf-8", errors="replace")
                if msg.payload else ""
            )
            self.dispatch(msg.topic, payload)
        except Exception:
            # dispatch() already swallows, but belt-and-braces: a bad
            # msg object must never escape the paho network thread.
            log.exception("mqtt-sub: on_message handler failed")

    # ---- lifecycle -----------------------------------------------------

    def connect(self, timeout_s: float = 5.0) -> bool:
        """Connect + start paho's network loop; subscribe via on_connect.
        Returns True once connected, False on failure/timeout. Best-effort:
        a False return is logged, not raised — `start()` keeps the retry
        thread alive so a later broker recovery reconnects."""
        if not (self._host or "").strip():
            log.info("mqtt-sub: MQTT host not configured; skip")
            return False
        try:
            self._client = self._make_client()
            self._client.on_connect = self._on_connect
            self._client.on_disconnect = self._on_disconnect
            self._client.on_message = self._on_message
            u, p = sub_username(), sub_password()
            if u:
                self._client.username_pw_set(u, p or "")
            self._client.connect(self._host, self._port, keepalive=60)
            self._client.loop_start()
        except Exception as e:
            log.warning("mqtt-sub: connect failed: %s", e)
            return False
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self._connected:
                return True
            time.sleep(0.05)
        log.warning("mqtt-sub: connect timed out (host=%s:%s)",
                    self._host, self._port)
        return False

    def _run_loop(self) -> None:
        """Connect, then sit idle while paho's own loop thread services the
        socket. If the initial connect fails, retry on a slow cadence until
        `.stop()` — paho's loop handles reconnect once connected, so this
        retry only covers the broker being down at startup."""
        backoff_s = 30.0
        while not self._stop.is_set():
            if self.connect():
                # Connected; paho's loop_start thread now does the work.
                # Park here until asked to stop (cheap wait, no busy poll).
                self._stop.wait()
                break
            # Initial connect failed; back off and retry (never crash).
            log.info("mqtt-sub: broker unreachable; retrying in %.0fs", backoff_s)
            self._stop.wait(backoff_s)
        self.disconnect()

    def start(self) -> threading.Thread:
        """Spawn the daemon connect/retry thread. Idempotent."""
        self._stop.clear()
        t = threading.Thread(
            target=self._run_loop, name="mqtt-subscriber", daemon=True
        )
        self._thread = t
        t.start()
        return t

    def disconnect(self) -> None:
        if self._client is None:
            return
        try:
            self._client.loop_stop()
            self._client.disconnect()
        except Exception:
            pass
        self._connected = False

    def stop(self) -> None:
        self._stop.set()
        self.disconnect()


# Process-wide handle so the WebUI's GET /mqtt/status can read the live
# subscriber's snapshot even though it runs in the subconscious process.
# (The WebUI shares this module's memory only when co-hosted; when the
# WebUI is a separate process it falls back to "no subscriber" — the
# status endpoint degrades to reporting the configured env, see server.py.)
_ACTIVE_SUBSCRIBER: "MQTTSubscriber | None" = None


def active_subscriber() -> "MQTTSubscriber | None":
    """Return the process-wide subscriber started by
    `spawn_default_subscriber()`, or None if none is running."""
    return _ACTIVE_SUBSCRIBER


def spawn_default_subscriber() -> "MQTTSubscriber | None":
    """Construct + start a subscriber from env config, OR return None when
    no topics are configured (the default — default behaviour unchanged).

    Wired from `subconscious/service.py` at startup, mirroring
    `auto_quiet.spawn_default_controller`. Returns the subscriber so the
    caller can `.stop()` it on shutdown.
    """
    global _ACTIVE_SUBSCRIBER
    topic_map = parse_topic_map(os.environ.get("REACHY_MQTT_SUB_TOPICS"))
    if not topic_map:
        log.info("mqtt-sub: REACHY_MQTT_SUB_TOPICS unset/empty — subscriber "
                 "not started (default)")
        return None
    if not sub_host():
        log.info("mqtt-sub: MQTT host not configured; subscriber not started")
        return None
    sub = MQTTSubscriber(topic_map)
    sub.start()
    _ACTIVE_SUBSCRIBER = sub
    log.info("mqtt-sub: started with %d configured topic(s) on %s:%s",
             len(topic_map), sub._host, sub._port)
    return sub
