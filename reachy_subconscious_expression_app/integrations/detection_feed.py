"""M96 — detection feed: tail the guard gallery, fan detection events out.

The DETECTION-typed sibling of the M95 categorisation dispatcher. Where
:mod:`dispatcher` tails the categorisation ring and emits ``categorisation``
events, this daemon tails the guard-mode gallery for NEW detection-bearing
frames (M86 detector + M99 consensus, via ``guard.gallery.has_detection``) and
emits a ``detection`` event per frame to every enabled integration that consumes
that type (e.g. the FTP frame-uploader).

Design (mirrors dispatcher.py)
------------------------------
* **Tail from EOF.** The first tick records the existing detection frames' ids
  as already-seen WITHOUT delivering — a fresh process doesn't re-upload the
  backlog. Thereafter only frames whose id we haven't seen are delivered.
* **Deliver each new frame (deduped by id).** Unlike the categorisation
  dispatcher (which posts a single summary of the LATEST utterance), detection
  uploads are archival — every detected frame matters — so all new frames are
  delivered, oldest→newest, deduped by gallery id. A ``max_per_tick`` cap bounds
  a burst so a flood of detections can't hammer the server in one tick.
* **Best-effort.** Each ``on_event`` is wrapped; a raising integration can't
  starve its siblings or crash the loop. The loop catches everything.
* **No-op when idle.** No detection-handling integration enabled ⇒ the tick just
  advances the seen-set; an install with nothing configured pays one cheap
  gallery read per poll.

Injectable for tests: the frame reader and the enabled-provider are
constructor-injectable and :meth:`tick` is pure (no sleeps).
"""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from . import registry

log = logging.getLogger("integrations.detection_feed")

ENV_MAX_PER_TICK = "REACHY_DETECTION_MAX_PER_TICK"
DEFAULT_MAX_PER_TICK = 5
ENV_SCAN_LIMIT = "REACHY_DETECTION_SCAN_LIMIT"
DEFAULT_SCAN_LIMIT = 40
POLL_S = 5.0


def _default_max_per_tick() -> int:
    raw = os.environ.get(ENV_MAX_PER_TICK)
    if raw is None:
        return DEFAULT_MAX_PER_TICK
    try:
        n = int(raw)
        return n if n > 0 else DEFAULT_MAX_PER_TICK
    except (TypeError, ValueError):
        return DEFAULT_MAX_PER_TICK


def _read_detection_frames(limit: int) -> list[dict]:
    """Newest-first notify-worthy gallery frames (best-effort, [] on error).

    A frame is notify-worthy only when ``guard.gallery.is_notify_worthy``
    accepts it: ``has_detection`` PLUS either LLM-verified consensus or a
    detector confidence at/above ``REACHY_GUARD_NOTIFY_MIN_CONF`` (default
    0.70). Low-conf YOLO-only hits stay in the gallery; they do not page
    Slack/FTP."""
    try:
        from ..guard.gallery import GuardGallery, is_notify_worthy
        require_verified = False
        try:
            from ..guard.vision_llm import VisionLLMClient
            require_verified = VisionLLMClient().is_configured()
        except Exception:
            require_verified = False
        entries = GuardGallery().list_entries(limit=limit)
        return [
            m for m in entries
            if isinstance(m, dict)
            and is_notify_worthy(m, require_verified=require_verified)
        ]
    except Exception:  # noqa: BLE001
        log.debug("detection_feed: gallery read failed (non-fatal)", exc_info=True)
        return []


def _labels_of(meta: dict) -> list[str]:
    """Best-effort detector labels for a frame, for the event + remote filename."""
    out: list[str] = []
    for d in (meta.get("detections") or []):
        if isinstance(d, dict):
            lbl = d.get("label")
            if lbl:
                out.append(str(lbl))
        elif d:
            out.append(str(d))
    return out


def _to_event(meta: dict) -> dict:
    """Build a typed detection event from a gallery sidecar dict."""
    confs = []
    for d in (meta.get("detections") or []):
        if isinstance(d, dict) and isinstance(d.get("confidence"), (int, float)):
            confs.append(float(d["confidence"]))
    return {
        "type": "detection",
        "id": meta.get("id"),
        "ts": meta.get("ts"),
        "labels": _labels_of(meta),
        "session": meta.get("session"),
        "body_yaw": meta.get("body_yaw"),
        "consensus": meta.get("consensus"),
        "detections": meta.get("detections") or [],
        "max_confidence": max(confs) if confs else None,
        "spoken": (meta.get("llm_description") or "").strip() or None,
    }


@dataclass
class DetectionFeed:
    """Daemon poller fanning NEW detection frames to detection integrations."""

    poll_s: float = POLL_S
    max_per_tick: int = field(default_factory=_default_max_per_tick)
    scan_limit: int = field(
        default_factory=lambda: int(
            os.environ.get(ENV_SCAN_LIMIT, DEFAULT_SCAN_LIMIT) or DEFAULT_SCAN_LIMIT))
    read_frames: Callable[[int], list[dict]] = _read_detection_frames
    enabled_provider: Callable[[], list] = registry.enabled_integrations

    def __post_init__(self) -> None:
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._seen: set[str] = set()
        self._primed = False

    # -- one tick ------------------------------------------------------------

    def tick(self) -> dict[str, Any]:
        """Process the gallery once. Returns a verdict dict for tests/logging."""
        frames = self._safe_read()

        if not self._primed:
            self._seen = {self._fid(m) for m in frames if self._fid(m)}
            self._primed = True
            return {"verdict": "primed", "delivered": 0, "seen": len(self._seen)}

        # New = not-yet-seen, oldest→newest (frames come newest-first).
        new = [m for m in reversed(frames)
               if self._fid(m) and self._fid(m) not in self._seen]
        for m in new:
            self._seen.add(self._fid(m))
        if not new:
            return {"verdict": "noop", "delivered": 0, "seen": len(self._seen)}

        targets = [t for t in self._safe_enabled() if t.handles("detection")]
        if not targets:
            return {"verdict": "idle", "delivered": 0, "seen": len(self._seen)}

        # Bound a burst; deliver the most-recent ``max_per_tick`` (drop the
        # oldest if a huge backlog appeared at once — they're already archived in
        # the gallery, and the cap keeps us from hammering the server).
        batch = new[-self.max_per_tick:] if self.max_per_tick > 0 else new
        delivered = 0
        for m in batch:
            if self._fan_out(_to_event(m), targets):
                delivered += 1
        return {"verdict": "delivered", "delivered": delivered,
                "seen": len(self._seen), "new": len(new)}

    # -- internals -----------------------------------------------------------

    @staticmethod
    def _fid(meta: dict) -> str:
        return str(meta.get("id") or "")

    def _fan_out(self, event: dict, targets: list) -> bool:
        any_ok = False
        for integ in targets:
            try:
                integ.on_event(dict(event))
                any_ok = True
            except Exception:  # noqa: BLE001 — one bad integration must not block the rest
                log.warning("integration %r on_event raised (swallowed)",
                            getattr(integ, "key", "?"), exc_info=True)
        return any_ok

    def _safe_read(self) -> list[dict]:
        try:
            return [m for m in self.read_frames(self.scan_limit) if isinstance(m, dict)]
        except Exception:  # noqa: BLE001
            log.debug("detection_feed: read failed (non-fatal)", exc_info=True)
            return []

    def _safe_enabled(self) -> list:
        try:
            return list(self.enabled_provider())
        except Exception:  # noqa: BLE001
            log.debug("detection_feed: enabled_provider raised (non-fatal)", exc_info=True)
            return []

    # -- thread plumbing -----------------------------------------------------

    def run_loop(self) -> None:
        log.info("integrations detection feed started (poll=%.0fs max_per_tick=%d)",
                 self.poll_s, self.max_per_tick)
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:  # noqa: BLE001 — the loop must never crash its host
                log.exception("detection feed: tick raised; continuing")
            self._stop.wait(self.poll_s)
        log.info("integrations detection feed stopped")

    def start(self) -> threading.Thread:
        if self._thread is not None and self._thread.is_alive():
            return self._thread
        self._stop.clear()
        t = threading.Thread(target=self.run_loop,
                             name="integrations-detection-feed", daemon=True)
        self._thread = t
        t.start()
        return t

    def stop(self) -> None:
        self._stop.set()


def spawn_default_detection_feed() -> DetectionFeed | None:
    """Construct + start the detection feed, but only if a detection-consuming
    integration is registered (else it's pointless). Started disabled-tolerant:
    the enabled set is re-read each tick, so flipping the FTP toggle live works."""
    try:
        if not any(t.handles("detection") for t in registry.all_integrations()):
            log.info("detection feed: no detection integration registered — not starting")
            return None
        feed = DetectionFeed()
        feed.start()
        return feed
    except Exception:  # noqa: BLE001 — startup must never crash the WebUI
        log.exception("detection feed: failed to start (non-fatal)")
        return None
