"""M50.2 — noise-aware auto-quiet controller.

Background daemon thread that reads M50.1's `/tmp/reachy-ambient-noise.json`
on a slow poll and auto-activates quiet mode when the room has been
sustained-loud for >= REACHY_AUTO_QUIET_SUSTAINED_S.

Asymmetric by design:
  noisy room   → robot adapts (auto-activate quiet)
  silent room  → user is in charge (NEVER auto-deactivate)

Manual vs auto activation is distinguished via a tiny "source-tracker"
file at `/tmp/reachy-quiet-source.json`:

  {"source": "manual" | "ambient-noise-auto",
   "set_at": <epoch>,
   "rms_avg_at_trigger": <float | null>}

The WebUI POST/DELETE handlers for `/notify/quiet` call
`record_quiet_source("manual")` so a user toggle is unmistakable; this
controller calls `record_quiet_source("ambient-noise-auto", ...)`
just before invoking `set_quiet_window(...)`. The cooldown check reads
the same file: if the most recent source was `"manual"` and `set_at`
is within REACHY_AUTO_QUIET_COOLDOWN_S, the controller defers (the
user just spoke; they win).

Safety constraints, in order of importance:
  1. NEVER auto-deactivate. The 30-min auto-window expires naturally.
  2. NEVER shorten an existing longer window. If a user-set quiet
     window is longer than our auto-30-min, leave it alone.
  3. NEVER block the subconscious main loop — runs in `daemon=True`
     thread, 30s poll interval, all I/O wrapped in try/except.
  4. Stale ambient file (mtime > 60s) or missing file → no-op.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Optional

from ..core.state_paths import persistent_path as _persistent_path

log = logging.getLogger("auto_quiet")

# ---- env-tunable knobs --------------------------------------------------

# Master switch. "1" = on, "0" = off. Default on. Anything else off too.
def _env_bool(name: str, default: str) -> bool:
    return os.environ.get(name, default).strip().lower() in ("1", "true", "yes", "on")


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


# Defaults match the spec; the env reads happen lazily at controller-start
# so tests can `monkeypatch.setenv(...)` before constructing the controller.
DEFAULT_ON = "1"
DEFAULT_SUSTAINED_S = 300.0    # 5 min sustained-loud before activation
DEFAULT_COOLDOWN_S = 3600.0    # 1 h cooldown after any manual toggle
DEFAULT_WINDOW_S = 1800.0      # 30 min auto-activation window
DEFAULT_POLL_S = 30.0          # how often the thread wakes (cheap)
DEFAULT_STALE_S = 60.0         # ambient file mtime older than this → ignore

# Module-level paths so tests can monkeypatch them between calls.
# AMBIENT_NOISE_FILE stays on /tmp by design — M50.1 re-publishes it every
# 5 s, no value in persisting a stale snapshot across reboots.
AMBIENT_NOISE_FILE = Path(
    os.environ.get("REACHY_AMBIENT_NOISE_FILE", "/tmp/reachy-ambient-noise.json")
)
# M51 — these two carry state that should survive a Pi reboot:
#   QUIET_SOURCE_FILE         drives the manual-vs-auto cooldown decision
#   AUTO_QUIET_HISTORY_FILE   feeds the Signals-tab history widget
QUIET_SOURCE_FILE = _persistent_path(
    "REACHY_QUIET_SOURCE_FILE", "quiet-source.json"
)
AUTO_QUIET_HISTORY_FILE = _persistent_path(
    "REACHY_AUTO_QUIET_HISTORY_FILE", "auto-quiet-history.jsonl"
)


def _append_history(payload: dict) -> None:
    """Append one JSON object to the M50.3 auto-quiet history file.
    Best-effort: any I/O failure is swallowed."""
    p = AUTO_QUIET_HISTORY_FILE
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a") as f:
            f.write(json.dumps(payload) + "\n")
    except Exception:
        log.exception("auto_quiet: history append failed (non-fatal)")


# ---- quiet-source tracking (manual vs auto) -----------------------------

def record_quiet_source(
    source: str,
    rms_avg_at_trigger: Optional[float] = None,
    now: Optional[float] = None,
) -> None:
    """Stamp `/tmp/reachy-quiet-source.json` so the WebUI can label this
    quiet window as `"manual"` or `"ambient-noise-auto"`, and so the
    auto-quiet controller's cooldown logic can tell the two apart.

    Called from:
      - this module's controller, just before `set_quiet_window(...)`
        with source="ambient-noise-auto"
      - webui/server.py's POST/DELETE on `/notify/quiet` with
        source="manual"

    Best-effort: any I/O failure is logged + swallowed. Source tracking
    is observational; never let it crash a route or the controller.
    """
    payload = {
        "source": source,
        "set_at": float(now if now is not None else time.time()),
        "rms_avg_at_trigger": (
            float(rms_avg_at_trigger) if rms_avg_at_trigger is not None else None
        ),
    }
    p = QUIET_SOURCE_FILE
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        with open(tmp, "w", encoding="utf-8") as _f:
            _f.write(json.dumps(payload))
            _f.flush()
            os.fsync(_f.fileno())
        tmp.replace(p)
    except Exception:
        log.exception("record_quiet_source(%r) failed (non-fatal)", source)


def read_quiet_source() -> Optional[dict]:
    """Return the parsed `/tmp/reachy-quiet-source.json` payload, or None
    if missing / malformed. Never raises."""
    p = QUIET_SOURCE_FILE
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text())
        if not isinstance(data, dict):
            return None
        return data
    except Exception:
        return None


def _restore_quiet_source(prev: Optional[dict]) -> None:
    """Rollback the quiet-source file to a previously saved state.

    Called when set_quiet_window fails after we already stamped the file so we
    don't leave an orphan 'ambient-noise-auto' row that silently erases a
    prior 'manual' source and kills the manual cooldown."""
    p = QUIET_SOURCE_FILE
    try:
        if prev is None:
            p.unlink(missing_ok=True)
        else:
            tmp = p.with_suffix(p.suffix + ".tmp")
            with open(tmp, "w", encoding="utf-8") as _f:
                _f.write(json.dumps(prev))
                _f.flush()
                os.fsync(_f.fileno())
            tmp.replace(p)
    except Exception:
        log.debug("_restore_quiet_source: rollback failed (non-fatal)", exc_info=True)


# ---- ambient-noise file reading -----------------------------------------

def _read_ambient(stale_after_s: float, now: float) -> Optional[dict]:
    """Return the parsed ambient-noise JSON if present AND fresh
    (mtime within stale_after_s seconds of `now`); else None."""
    p = AMBIENT_NOISE_FILE
    if not p.exists():
        return None
    try:
        mtime = p.stat().st_mtime
    except OSError:
        return None
    if (now - mtime) > stale_after_s:
        return None
    try:
        data = json.loads(p.read_text())
        if not isinstance(data, dict):
            return None
        return data
    except Exception:
        return None


def _loud_threshold(ambient: dict) -> Optional[float]:
    """Pull the 'loud' threshold out of the ambient payload's
    `thresholds` dict. Returns None if the field is missing/garbled —
    in which case we cannot make an activation decision (no-op)."""
    thresholds = ambient.get("thresholds")
    if not isinstance(thresholds, dict):
        return None
    loud = thresholds.get("loud")
    try:
        return float(loud) if loud is not None else None
    except (TypeError, ValueError):
        return None


# ---- the controller -----------------------------------------------------

class AutoQuietController:
    """One-shot stateful tick callable. Owns the in-memory "first-loud"
    timestamp + a thread to drive ticks. Tests usually drive `.tick()`
    directly with monkeypatched time; production wires up `.start()`."""

    def __init__(
        self,
        sustained_s: Optional[float] = None,
        cooldown_s: Optional[float] = None,
        window_s: Optional[float] = None,
        poll_s: Optional[float] = None,
        stale_after_s: Optional[float] = None,
        enabled: Optional[bool] = None,
    ) -> None:
        self.sustained_s = (
            sustained_s if sustained_s is not None
            else _env_float("REACHY_AUTO_QUIET_SUSTAINED_S", DEFAULT_SUSTAINED_S)
        )
        self.cooldown_s = (
            cooldown_s if cooldown_s is not None
            else _env_float("REACHY_AUTO_QUIET_COOLDOWN_S", DEFAULT_COOLDOWN_S)
        )
        self.window_s = (
            window_s if window_s is not None
            else _env_float("REACHY_AUTO_QUIET_WINDOW_S", DEFAULT_WINDOW_S)
        )
        self.poll_s = (
            poll_s if poll_s is not None
            else _env_float("REACHY_AUTO_QUIET_POLL_S", DEFAULT_POLL_S)
        )
        self.stale_after_s = (
            stale_after_s if stale_after_s is not None
            else _env_float("REACHY_AUTO_QUIET_STALE_S", DEFAULT_STALE_S)
        )
        self.enabled = (
            enabled if enabled is not None
            else _env_bool("REACHY_AUTO_QUIET_ON_NOISE", DEFAULT_ON)
        )

        # When did we FIRST see rms_5min_avg > loud_threshold in the
        # current sustained-loud streak? None = not currently above.
        self._first_loud_at: Optional[float] = None

        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # ---- streak bookkeeping -----------------------------------------

    def _reset_streak(self) -> None:
        self._first_loud_at = None

    def _streak_seconds(self, now: float) -> float:
        if self._first_loud_at is None:
            return 0.0
        return max(0.0, now - self._first_loud_at)

    # ---- single tick (testable in isolation) -------------------------

    def tick(self, now: Optional[float] = None) -> Optional[str]:
        """One controller tick. Returns a short reason-tag for tests/logs
        describing the decision:

          "disabled"          — env switch off
          "no-ambient-file"   — file missing or unreadable
          "stale"             — mtime > stale_after_s
          "no-threshold"      — ambient payload lacks thresholds.loud
          "below"             — rms_5min_avg <= loud (streak reset)
          "building (X/Y s)"  — above threshold but not yet sustained
          "cooldown-manual"   — user toggled recently; defer
          "already-longer"    — existing quiet window > our auto-window
          "activated"         — set_quiet_window called this tick
        """
        if not self.enabled:
            self._reset_streak()
            return "disabled"

        t = now if now is not None else time.time()

        ambient = _read_ambient(self.stale_after_s, t)
        if ambient is None:
            # Don't reset the streak on a transient missing read — but
            # do reset on stale because the producer has likely stopped.
            # We can't distinguish "missing vs stale" cleanly here, so
            # be conservative: reset. A real loud streak will rebuild
            # within sustained_s once the file is back.
            self._reset_streak()
            if not AMBIENT_NOISE_FILE.exists():
                return "no-ambient-file"
            return "stale"

        loud = _loud_threshold(ambient)
        if loud is None:
            self._reset_streak()
            return "no-threshold"

        rms_avg = ambient.get("rms_5min_avg")
        try:
            rms_avg_f = float(rms_avg) if rms_avg is not None else None
        except (TypeError, ValueError):
            rms_avg_f = None
        if rms_avg_f is None:
            self._reset_streak()
            return "below"  # treat unknown as not-loud (safe)

        # ---- streak tracking ----------------------------------------
        if rms_avg_f <= loud:
            self._reset_streak()
            return "below"

        if self._first_loud_at is None:
            self._first_loud_at = t

        streak = self._streak_seconds(t)
        if streak < self.sustained_s:
            return f"building ({int(streak)}/{int(self.sustained_s)} s)"

        # ---- cooldown check (manual toggle within last hour) --------
        src = read_quiet_source()
        if src is not None:
            try:
                set_at = float(src.get("set_at", 0.0))
            except (TypeError, ValueError):
                set_at = 0.0
            if (
                src.get("source") == "manual"
                and (t - set_at) < self.cooldown_s
            ):
                return "cooldown-manual"

        # ---- never-shorten check ------------------------------------
        from reachy_subconscious_expression_app.notifications import (
            quiet_mode_until,
            set_quiet_window,
        )
        existing_until = quiet_mode_until()
        prospective_until = t + self.window_s
        if existing_until is not None and existing_until >= prospective_until:
            # An existing window already extends past where we'd put it.
            # Don't shorten; don't re-stamp source either (the existing
            # window may be a manual one and we'd be lying about source).
            return "already-longer"

        # ---- activate -----------------------------------------------
        log.info(
            "auto_quiet: activating quiet mode for %ds (rms_5min_avg=%.3f "
            "sustained %ds > threshold %.3f)",
            int(self.window_s), rms_avg_f, int(streak), loud,
        )
        # Stamp source BEFORE set_quiet_window so a parallel reader
        # never sees a fresh quiet window without a matching source row.
        # Save the previous row so we can restore it if set_quiet_window fails
        # (orphan: we'd have overwritten "manual" with "ambient-noise-auto" even
        # though no window was set, silently killing the manual cooldown).
        _prev_src = read_quiet_source()
        record_quiet_source(
            "ambient-noise-auto",
            rms_avg_at_trigger=rms_avg_f,
            now=t,
        )
        try:
            set_quiet_window(self.window_s)
        except Exception:
            log.exception("set_quiet_window failed; auto-activation aborted")
            _restore_quiet_source(_prev_src)
            return "activate-failed"
        # M50.3 — append to history file so the Signals tab can show
        # when ambient noise triggered the auto-batching.
        _append_history({
            "ts": t,
            "rms_avg_at_trigger": rms_avg_f,
            "duration_s": float(self.window_s),
            "classification": str(ambient.get("classification") or "loud"),
        })
        return "activated"

    # ---- thread plumbing --------------------------------------------

    def run_loop(self) -> None:
        """Polls forever (until `.stop()`). Each iteration calls `tick()`
        and swallows any exception so the thread never dies."""
        log.info(
            "auto_quiet: controller started (enabled=%s, sustained=%ds, "
            "cooldown=%ds, window=%ds, poll=%ds)",
            self.enabled, int(self.sustained_s), int(self.cooldown_s),
            int(self.window_s), int(self.poll_s),
        )
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:
                log.exception("auto_quiet: tick raised; continuing")
            self._stop.wait(self.poll_s)
        log.info("auto_quiet: controller stopped")

    def start(self) -> threading.Thread:
        """Spawn the daemon poll thread. Idempotent."""
        if self._thread is not None and self._thread.is_alive():
            return self._thread
        self._stop.clear()
        t = threading.Thread(
            target=self.run_loop,
            name="auto-quiet-controller",
            daemon=True,
        )
        self._thread = t
        t.start()
        return t

    def stop(self) -> None:
        self._stop.set()
        # Join so an in-flight tick finishes before teardown moves on
        # (no last-tick file/mixer write racing shutdown). Bounded;
        # the loop wakes from _stop.wait() immediately on set.
        t = getattr(self, "_thread", None)
        if t is not None:
            t.join(timeout=2.0)


def spawn_default_controller() -> AutoQuietController:
    """Construct a controller from env defaults + start its daemon
    thread. Used by `subconscious/service.py` at startup. Returns the
    controller so the caller can `.stop()` it on shutdown if it wants."""
    ctrl = AutoQuietController()
    ctrl.start()
    return ctrl
