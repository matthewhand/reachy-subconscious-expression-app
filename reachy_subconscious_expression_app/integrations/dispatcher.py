"""M95 — the integration dispatcher: tail the categorisation ring, fan out.

A daemon poll loop (modelled on ``night_volume.NightVolumeScheduler``) that
tails the ``live_contracts`` transcript/categorisation ring and, on each NEW
event, calls :meth:`Integration.on_event` for every enabled integration.

Design
------
* **Tail from EOF.** On start we record the newest event's timestamp WITHOUT
  delivering it (we don't replay history a fresh process never saw — the same
  contract a ``tail -f`` gives). Thereafter only events strictly newer than the
  high-water mark are delivered. The ring is a whole-file JSONL rewrite, so we
  key off the event ``ts`` (monotonic append order) plus a per-ts identity guard
  so two utterances in the same clock tick aren't collapsed.

* **Debounce.** A chatty back-and-forth must not spam the channel. After a
  delivery the loop won't deliver again until ``min_interval_s`` has elapsed
  (env ``REACHY_INTEGRATIONS_MIN_INTERVAL_S``, default 60). When several events
  arrive inside one window only the NEWEST is delivered once the window opens;
  the rest are dropped (they're stale by then — a posted summary of the latest
  utterance is what the operator wants, not a backlog).

* **Best-effort.** Every ``on_event`` is wrapped in try/except so a raising
  integration can't take down the loop or starve its siblings. The poll loop
  itself catches everything — it must never crash its host (the WebUI).

* **No-op when idle.** If no integration is enabled the tick does nothing
  beyond advancing the high-water mark, so an install with nothing configured
  pays only a cheap file read per poll.

Injectability for tests: the clock (``monotonic``) and the ring reader are
constructor-injectable, and :meth:`tick` is pure (no sleeps) so the debounce
and tail-from-EOF logic test with a fake clock and no real time.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

from ..core import live_contracts
from . import registry

log = logging.getLogger("integrations.dispatcher")

ENV_MIN_INTERVAL = "REACHY_INTEGRATIONS_MIN_INTERVAL_S"
DEFAULT_MIN_INTERVAL_S = 60.0
POLL_S = 5.0
# Bounded cap for the seen-ID set: 2 000 IDs covers many hours of realistic
# conversation traffic at 1 event / 5 min (i.e. >160 days) before eviction
# starts.  Memory cost: ~2 000 × ~80 bytes ≈ 160 KB.
_MAX_SEEN_IDS = 2000


def _default_min_interval() -> float:
    raw = os.environ.get(ENV_MIN_INTERVAL)
    if raw is None:
        return DEFAULT_MIN_INTERVAL_S
    try:
        val = float(raw)
        return val if val >= 0 else DEFAULT_MIN_INTERVAL_S
    except (TypeError, ValueError):
        return DEFAULT_MIN_INTERVAL_S


def _event_ts(event: dict) -> float:
    try:
        return float(event.get("ts") or 0.0)
    except (TypeError, ValueError):
        return 0.0


@dataclass
class IntegrationDispatcher:
    """Daemon poller fanning NEW categorised events to enabled integrations.

    Parameters
    ----------
    min_interval_s:
        Debounce floor between deliveries (default from env / 60s).
    poll_s:
        Sleep between polls of the ring (default 5s).
    read_events:
        Injectable ring reader (defaults to ``live_contracts.read_transcript_events``).
    enabled_provider:
        Injectable supplier of the fan-out set (defaults to the registry's
        ``enabled_integrations``).
    monotonic:
        Injectable monotonic clock for the debounce (defaults to ``time.monotonic``).
    """

    min_interval_s: float = field(default_factory=_default_min_interval)
    poll_s: float = POLL_S
    read_events: Callable[..., list[dict]] = live_contracts.read_transcript_events
    enabled_provider: Callable[[], list] = registry.enabled_integrations
    monotonic: Callable[[], float] = time.monotonic

    def __post_init__(self) -> None:
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        # Seen-ID set: every event ID observed since startup lives here until
        # evicted (FIFO, capped at _MAX_SEEN_IDS).  This replaces the old
        # ts-high-water-mark so a backward NTP step can't silently drop events
        # whose wall-clock ts is below the old HWM.
        self._seen_ids: set[str] = set()
        self._seen_ids_order: deque[str] = deque()
        # _hwm_ts is kept ONLY for logging / verdict reporting; it no longer
        # drives the "is this event new?" decision.
        self._hwm_ts: float | None = None
        # Monotonic stamp of the last delivery, for the debounce.
        self._last_delivery_m: float | None = None
        self._primed = False

    # -- identity ------------------------------------------------------------

    @staticmethod
    def _event_id(event: dict) -> str:
        """A stable-enough identity for de-dup within one ts (the ring carries
        no id). Combines ts + role + text so same-tick distinct utterances stay
        distinct; identical re-reads collapse."""
        return f"{_event_ts(event):.6f}|{event.get('role')}|{event.get('text')}"

    # -- one tick ------------------------------------------------------------

    def tick(self) -> dict[str, Any]:
        """Process the ring once. Returns a verdict dict for tests/logging.

        Verdict keys: ``verdict`` (primed/noop/debounced/delivered/idle),
        ``delivered_ts`` (ts of the event delivered, if any), ``fanned`` (count
        of integrations the event was handed to).
        """
        events = self._safe_read()

        # First tick primes the high-water mark to EOF WITHOUT delivering —
        # tail-from-EOF semantics (don't replay pre-existing history).
        if not self._primed:
            self._prime(events)
            return {"verdict": "primed", "delivered_ts": None, "fanned": 0,
                    "hwm_ts": self._hwm_ts}

        new_events = [e for e in events if self._is_new(e)]
        if not new_events:
            return {"verdict": "noop", "delivered_ts": None, "fanned": 0,
                    "hwm_ts": self._hwm_ts}

        # Advance the high-water mark over EVERYTHING we've now seen, regardless
        # of whether we deliver (so dropped events aren't re-evaluated later).
        for e in new_events:
            self._mark_seen(e)

        # Debounce: only one delivery per min_interval window. If we're still
        # inside the window, the new events are dropped (already marked seen).
        if not self._debounce_ok():
            return {"verdict": "debounced", "delivered_ts": None, "fanned": 0,
                    "hwm_ts": self._hwm_ts}

        # Deliver the NEWEST new event only (a single summary of the latest
        # utterance — not a backlog flush). new_events is in append (chronology)
        # order, so the last element is the truly-latest utterance; max(key=ts)
        # was both first-wins on equal-ts ties (delivering the OLDER of a
        # same-tick pair) and wrong under a backward clock step.
        newest = new_events[-1]
        targets = self._safe_enabled()
        if not targets:
            # Nothing enabled — advance the debounce so we don't thrash, but
            # report idle so the operator/tests can tell it was a no-op fan-out.
            return {"verdict": "idle", "delivered_ts": _event_ts(newest),
                    "fanned": 0, "hwm_ts": self._hwm_ts}

        fanned = self._fan_out(newest, targets)
        self._last_delivery_m = self.monotonic()
        return {"verdict": "delivered", "delivered_ts": _event_ts(newest),
                "fanned": fanned, "hwm_ts": self._hwm_ts}

    # -- tick internals ------------------------------------------------------

    def _prime(self, events: list[dict]) -> None:
        """Seed the seen-ID set with every event currently in the ring so the
        first live tick starts from the true tail (no history replay)."""
        for e in events:
            self._mark_seen(e)
        if events:
            self._hwm_ts = max(_event_ts(e) for e in events)
        self._primed = True

    def _is_new(self, event: dict) -> bool:
        """True iff we have never seen this event ID before.

        Identity-based (not ts-based) so a backward NTP step that lowers
        the system clock below the old high-water mark cannot silently drop
        legitimately new events.
        """
        return self._event_id(event) not in self._seen_ids

    def _mark_seen(self, event: dict) -> None:
        eid = self._event_id(event)
        if eid in self._seen_ids:
            return
        self._seen_ids.add(eid)
        self._seen_ids_order.append(eid)
        # Evict oldest entry if the set exceeds its cap.
        while len(self._seen_ids) > _MAX_SEEN_IDS:
            old = self._seen_ids_order.popleft()
            self._seen_ids.discard(old)
        # Keep _hwm_ts updated for logging (not for ordering decisions).
        ts = _event_ts(event)
        if self._hwm_ts is None or ts > self._hwm_ts:
            self._hwm_ts = ts

    def _debounce_ok(self) -> bool:
        if self.min_interval_s <= 0 or self._last_delivery_m is None:
            return True
        return (self.monotonic() - self._last_delivery_m) >= self.min_interval_s

    def _fan_out(self, event: dict, targets: list) -> int:
        # This dispatcher tails the categorisation ring, so its events are
        # type="categorisation" (M96 typed-event routing). Tag it and deliver
        # only to integrations that consume this type — a detection-only
        # integration (e.g. FTP) is skipped here and served by the detection feed.
        event = dict(event)
        event.setdefault("type", "categorisation")
        etype = event.get("type")
        fanned = 0
        for integ in targets:
            try:
                if not integ.handles(etype):
                    continue
                integ.on_event(event)
                fanned += 1
            except Exception:  # noqa: BLE001 — one bad integration must not block the rest
                log.warning("integration %r on_event raised (swallowed)",
                            getattr(integ, "key", "?"), exc_info=True)
        return fanned

    def _safe_read(self) -> list[dict]:
        try:
            evts = self.read_events()
            return [e for e in evts if isinstance(e, dict)]
        except Exception:  # noqa: BLE001
            log.debug("dispatcher: ring read failed (non-fatal)", exc_info=True)
            return []

    def _safe_enabled(self) -> list:
        try:
            return list(self.enabled_provider())
        except Exception:  # noqa: BLE001
            log.debug("dispatcher: enabled_provider raised (non-fatal)", exc_info=True)
            return []

    # -- thread plumbing -----------------------------------------------------

    def run_loop(self) -> None:
        log.info("integrations dispatcher started (min_interval=%.0fs poll=%.0fs)",
                 self.min_interval_s, self.poll_s)
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:  # noqa: BLE001 — the loop must never crash its host
                log.exception("integrations dispatcher: tick raised; continuing")
            self._stop.wait(self.poll_s)
        log.info("integrations dispatcher stopped")

    def start(self) -> threading.Thread:
        if self._thread is not None and self._thread.is_alive():
            return self._thread
        self._stop.clear()
        t = threading.Thread(target=self.run_loop,
                             name="integrations-dispatcher", daemon=True)
        self._thread = t
        t.start()
        return t

    def stop(self) -> None:
        self._stop.set()


def spawn_default_dispatcher() -> IntegrationDispatcher | None:
    """Construct + start the dispatcher daemon, but only if something could
    ever fire.

    Guard: if NO integration is registered the dispatcher is pointless, so we
    return None and start no thread. We deliberately DO start when integrations
    are registered-but-disabled — the operator can flip a toggle live (the
    fan-out set is re-read every tick), and an idle tick is just one cheap file
    read. Called by the WebUI server at startup (network-capable process).
    """
    try:
        if not registry.all_integrations():
            log.info("integrations dispatcher: no integrations registered — not starting")
            return None
        disp = IntegrationDispatcher()
        disp.start()
        return disp
    except Exception:  # noqa: BLE001 — startup must never crash the WebUI
        log.exception("integrations dispatcher: failed to start (non-fatal)")
        return None
