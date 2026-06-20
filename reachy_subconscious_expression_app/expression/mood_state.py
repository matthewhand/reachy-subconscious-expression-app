"""M27 v2 — live Reachy mood model.

Tracks current (valence, arousal, engagement) and exposes:
  - update sources (idle time, chat events, milestone outcomes)
  - thread-safe read for the WebUI signals tab + the body-control primitive picker
  - exponential decay back toward a calm baseline so a brief spike doesn't pin

Decoupled from the subconscious thread: any thread can call `on_event()` /
`on_idle_tick()`, and any thread can `snapshot()`. The persisted state file
is optional — when present, lets the mood survive a chat-thread restart.

The static foundation (12 categories tagged from 101 primitives, the
`pool_for_mood()` ranking) is in `primitive_tags.py`. This file connects
that foundation to the live runtime.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
from dataclasses import asdict
from pathlib import Path
from typing import Callable

from .primitive_tags import MoodAxes


log = logging.getLogger("mood")

# Decay half-life: how long it takes a transient spike to lose half its
# distance from the baseline. Short enough that an "excited" reply doesn't
# linger for 10 minutes; long enough that the mood feels continuous.
DECAY_HALFLIFE_S = 90.0

# Calm baseline. The mood drifts toward this when idle.
BASELINE = MoodAxes(valence=0.0, arousal=0.0, engagement=0.5)

DEFAULT_STATE_FILE = (
    Path.home() / "reachy-subconscious-expression-app"
    / "external_profiles" / "subconscious_expression"
    / "mood_state.json"
)


def _clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def _ema_blend(current: float, target: float, weight: float) -> float:
    """Move `current` toward `target` by `weight` (0..1). 0 = no change."""
    return current + weight * (target - current)


class MoodState:
    """Thread-safe live mood with decay + event-driven updates.

    Read-mostly: `snapshot()` is fast. Writes (`on_event`, `on_idle_tick`)
    take a short lock.
    """

    def __init__(self, *, state_path: Path | None = None,
                 baseline: MoodAxes = BASELINE,
                 decay_halflife_s: float = DECAY_HALFLIFE_S,
                 clock: Callable[[], float] | None = None) -> None:
        self._lock = threading.Lock()
        self._baseline = baseline
        self._halflife_s = decay_halflife_s
        self._mood = MoodAxes(baseline.valence, baseline.arousal, baseline.engagement)
        # Injectable monotonic clock (M27) — tests drive deterministic decay
        # curves without sleeping; production uses time.monotonic.
        self._clock = clock or time.monotonic
        self._last_decay_ts = self._clock()
        self._state_path = state_path or DEFAULT_STATE_FILE
        self._load()

    # ---- persistence -----------------------------------------------------

    def _load(self) -> None:
        if not self._state_path.exists():
            return
        try:
            data = json.loads(self._state_path.read_text())
        except Exception:
            log.warning("mood state unreadable; using baseline")
            return
        try:
            # Clamp on load: a hand-edited / damaged-but-parseable file must
            # not pin out-of-range axes (pool_for_mood assumes the bounds).
            self._mood = MoodAxes(
                valence=_clamp(float(data.get("valence", self._baseline.valence)), -1.0, 1.0),
                arousal=_clamp(float(data.get("arousal", self._baseline.arousal)), -1.0, 1.0),
                engagement=_clamp(float(data.get("engagement", self._baseline.engagement)), 0.0, 1.0),
            )
        except Exception:
            log.warning("mood state malformed; using baseline")

    def _save_locked(self) -> None:
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            _tmp = self._state_path.with_suffix(self._state_path.suffix + ".tmp")
            with open(_tmp, "w", encoding="utf-8") as _f:
                _f.write(json.dumps(asdict(self._mood), indent=2))
                _f.flush()
                os.fsync(_f.fileno())
            _tmp.replace(self._state_path)
        except Exception:
            log.warning("mood state save failed", exc_info=True)

    # ---- decay + reads ---------------------------------------------------

    def _apply_decay_locked(self, now: float) -> None:
        """Move the live mood toward baseline by an EMA-style step.

        Decay weight from a continuous half-life: after `halflife_s` seconds
        we want to be ~half-way to baseline, so weight = 1 - 2^(-dt/halflife).
        """
        dt = max(0.0, now - self._last_decay_ts)
        if dt <= 0:
            return
        weight = 1.0 - math.pow(2.0, -dt / self._halflife_s)
        self._mood = MoodAxes(
            valence=_ema_blend(self._mood.valence, self._baseline.valence, weight),
            arousal=_ema_blend(self._mood.arousal, self._baseline.arousal, weight),
            engagement=_ema_blend(self._mood.engagement, self._baseline.engagement, weight),
        )
        self._last_decay_ts = now

    def snapshot(self) -> MoodAxes:
        """Return the current mood after applying decay since the last access."""
        with self._lock:
            self._apply_decay_locked(self._clock())
            return MoodAxes(self._mood.valence, self._mood.arousal, self._mood.engagement)

    # ---- update sources --------------------------------------------------

    def on_event(self, *, valence_delta: float = 0.0, arousal_delta: float = 0.0,
                 engagement_delta: float = 0.0) -> MoodAxes:
        """Apply an event nudge (additive, clamped to [-1, 1] / [0, 1])."""
        with self._lock:
            self._apply_decay_locked(self._clock())
            self._mood = MoodAxes(
                valence=_clamp(self._mood.valence + valence_delta, -1.0, 1.0),
                arousal=_clamp(self._mood.arousal + arousal_delta, -1.0, 1.0),
                engagement=_clamp(self._mood.engagement + engagement_delta, 0.0, 1.0),
            )
            self._save_locked()
            return self._mood

    def on_idle_tick(self) -> MoodAxes:
        """Long idle gently drops arousal + engagement toward baseline.
        Useful when no events fire for a while — decay alone handles this
        but this is a hook for tests + explicit calls."""
        return self.on_event(arousal_delta=-0.02, engagement_delta=-0.02)

    def reset_to_baseline(self) -> None:
        with self._lock:
            self._mood = MoodAxes(self._baseline.valence,
                                  self._baseline.arousal,
                                  self._baseline.engagement)
            self._last_decay_ts = self._clock()
            self._save_locked()


# Canonical event-delta dispatch table. The conscious thread / wake-word
# listener / milestone announce can call MoodState.on_event(**MOOD_DELTAS[kind])
# rather than hand-picking the right numbers each time.
MOOD_DELTAS: dict[str, dict[str, float]] = {
    "wake":                {"valence_delta":  0.10, "arousal_delta": +0.20, "engagement_delta": +0.30},
    "user_speaks":         {"valence_delta":  0.00, "arousal_delta": +0.10, "engagement_delta": +0.20},
    "user_compliment":     {"valence_delta": +0.30, "arousal_delta": +0.10, "engagement_delta": +0.10},
    "user_complaint":      {"valence_delta": -0.30, "arousal_delta": +0.20, "engagement_delta": +0.10},
    "tool_call_succeeded": {"valence_delta": +0.10, "arousal_delta":  0.00, "engagement_delta": +0.05},
    "tool_call_failed":    {"valence_delta": -0.20, "arousal_delta": +0.10, "engagement_delta":  0.00},
    "milestone_done":      {"valence_delta": +0.30, "arousal_delta": +0.15, "engagement_delta": +0.10},
    "idle_30s":            {"valence_delta":  0.00, "arousal_delta": -0.05, "engagement_delta": -0.05},
    "going_to_sleep":      {"valence_delta":  0.00, "arousal_delta": -0.40, "engagement_delta": -0.40},
}


# Module-level singleton (one mood per process; persisted to disk).
_DEFAULT: MoodState | None = None


def default_state() -> MoodState:
    global _DEFAULT
    if _DEFAULT is None:
        _DEFAULT = MoodState()
    return _DEFAULT


def record_event(kind: str) -> MoodAxes | None:
    """Convenience: lookup `kind` in MOOD_DELTAS and apply. Unknown kind logs."""
    deltas = MOOD_DELTAS.get(kind)
    if deltas is None:
        log.warning("unknown mood event %r — no delta applied", kind)
        return None
    return default_state().on_event(**deltas)


# ---- conv-turn sentiment (M27) ---------------------------------------------
#
# Rule-based, fully offline: a finalized user turn is scanned for praise /
# complaint phrasing so chat CONTENT (not just chat presence) moves the mood.
# Deliberately a blunt instrument — word-boundary phrase lists, no LLM, no
# negation parsing. A miss costs nothing (plain "user_speaks" still fires)
# and a rare false positive is a ±0.3 valence nudge that decays away in
# ~90 s, so simplicity wins over cleverness here. Complaint patterns win
# mixed-sentiment text ("great, now it's broken" reads sarcastic).

_COMPLAINT_RE = re.compile(r"""\b(?:
      bad\s+(?:robot|job)
    | stop\s+(?:it|that)
    | shut\s+up
    | be\s+quiet
    | go\s+away
    | annoying
    | stupid
    | terrible
    | awful
    | useless
    | wrong
    | broken
    | not\s+working
    | (?:doesn|don|didn)'?t\s+work
    | i\s+(?:hate|(?:don|do\s+not)'?t?\s+like)\s+(?:you|that|this|it)
    | too\s+loud
)\b""", re.IGNORECASE | re.VERBOSE)

_COMPLIMENT_RE = re.compile(r"""\b(?:
      thank(?:s|\s+you)?
    | good\s+(?:robot|job|work|boy|girl)
    | well\s+done
    | awesome
    | amazing
    | brilliant
    | great
    | nice
    | cool
    | clever
    | cute
    | perfect
    | impressive
    | i\s+(?:love|like)\s+(?:you|that|this|it)
)\b""", re.IGNORECASE | re.VERBOSE)


def classify_turn_sentiment(text: str) -> str | None:
    """Classify a user turn as "user_complaint" / "user_compliment" / None.

    Pure + offline (regex phrase lists above). Complaint takes precedence
    when both match. Returns a MOOD_DELTAS event kind, ready for
    `record_event`.
    """
    if not text:
        return None
    if _COMPLAINT_RE.search(text):
        return "user_complaint"
    if _COMPLIMENT_RE.search(text):
        return "user_compliment"
    return None


def record_user_turn(text: str) -> list[str]:
    """The canonical "a finalized user turn arrived" mood update (M27).

    Always fires "user_speaks" (presence: someone is talking to us), then
    layers a sentiment event on top when the rule classifier detects praise
    or complaint in the turn content. Returns the kinds fired, in order —
    callers (the transcript tap) treat this as best-effort bookkeeping.
    """
    fired = ["user_speaks"]
    record_event("user_speaks")
    kind = classify_turn_sentiment(text)
    if kind is not None:
        record_event(kind)
        fired.append(kind)
    return fired
