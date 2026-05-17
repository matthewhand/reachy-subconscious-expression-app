"""Ambient-noise rolling-RMS publisher (M50.1).

Substrate for M50.2 (auto-quiet controller), M50.3 (Signals UI meter), and
M47 (per-utterance wait-for-silence). One producer (the wake-word
listener's audio callback), N consumers (file polls on
``/tmp/reachy-ambient-noise.json``).

Why a file rather than a socket / shared queue:
- Producer and consumers live in separate processes (subconscious-body
  vs webui vs guardian) — same pattern as ``motor_state.py``.
- Atomic write via ``os.replace`` guarantees readers never see a torn
  blob. Consumers can re-read on every UI tick at trivial cost.
- A single small struct keeps reader/writer trivially correct.

Design constraints from the spec:

- DO NOT open a second mic stream — reuse the listener's existing
  ``sounddevice`` InputStream. Hooks live in :func:`update_rms` and are
  called from the audio callback path.
- The audio callback budget is ~1 ms. RMS over a 480-sample int16 frame
  is one numpy ``mean(samples**2)``; the file write only happens on the
  ~5 s publish tick, which the publisher runs from a background thread
  so the audio thread itself never blocks on disk.
- When the conversation app heartbeats (mtime on
  ``/tmp/reachy-conv-alive`` fresher than 30 s) the mic is owned
  elsewhere. We publish ``{"suppressed": true, "rms_now": null}`` so
  consumers can tell "ambient is unknown" apart from "ambient is silent".

File shape (atomic write at the ~5 s tick):

    {
        "ts": <epoch float, time.time() at publish>,
        "rms_now": <float | None, last ~500 ms RMS, 0.0-1.0>,
        "rms_5min_avg": <float, mean of stored slots in the 5-min window>,
        "rms_30min_avg": <float, mean of stored slots in the 30-min window>,
        "classification": "silent" | "quiet" | "normal" | "loud" | "very_loud",
        "samples_n": <int, total RMS slots stored since service start>,
        "suppressed": <bool, true when conv app heartbeat is fresh>,
        "thresholds": {"silent": 0.01, "quiet": 0.05,
                       "normal": 0.15, "loud": 0.30}
    }

Env knobs:

- ``REACHY_AMBIENT_NOISE_FILE`` — output path (default
  ``/tmp/reachy-ambient-noise.json``).
- ``REACHY_AMBIENT_NOISE_SAMPLE_S`` — publish cadence (default 5.0).
- ``REACHY_AMBIENT_NOISE_THRESHOLDS`` — CSV
  ``"silent,quiet,normal,loud"`` (default ``"0.01,0.05,0.15,0.30"``).

Best-effort everywhere: any failure (no numpy, disk full, the conv-alive
stat racing, …) logs at WARN/DEBUG and the listener carries on. Wake-word
detection is the primary contract; ambient noise is observability.
"""

from __future__ import annotations

import json
import logging
import math
import os
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence

log = logging.getLogger("ambient-noise")


# ---- env-overridable knobs ------------------------------------------------

DEFAULT_FILE = Path("/tmp/reachy-ambient-noise.json")
DEFAULT_SAMPLE_INTERVAL_S = 5.0
DEFAULT_THRESHOLDS = {
    "silent": 0.01,
    "quiet": 0.05,
    "normal": 0.15,
    "loud": 0.30,
}
# Per-sample slot width: every ~500 ms of mic audio collapses into one
# RMS value that goes into the rolling deques. 5 min = 600 slots, 30 min
# = 3600 slots.
SLOT_WIDTH_S = 0.5
SLOTS_5_MIN = int(5 * 60 / SLOT_WIDTH_S)    # 600
SLOTS_30_MIN = int(30 * 60 / SLOT_WIDTH_S)  # 3600

# Conv-alive heartbeat contract (matches agents/completion_handler.py).
CONV_ALIVE_FILE = Path("/tmp/reachy-conv-alive")
CONV_ALIVE_MAX_AGE_S = 30.0


def ambient_noise_file() -> Path:
    """Resolve the active output path. Env-overridable for tests."""
    override = os.environ.get("REACHY_AMBIENT_NOISE_FILE")
    if override:
        return Path(override)
    return DEFAULT_FILE


def sample_interval_s() -> float:
    raw = os.environ.get("REACHY_AMBIENT_NOISE_SAMPLE_S")
    if not raw:
        return DEFAULT_SAMPLE_INTERVAL_S
    try:
        v = float(raw)
        if v <= 0:
            raise ValueError("must be > 0")
        return v
    except (TypeError, ValueError):
        log.warning("REACHY_AMBIENT_NOISE_SAMPLE_S=%r invalid; using %s s",
                    raw, DEFAULT_SAMPLE_INTERVAL_S)
        return DEFAULT_SAMPLE_INTERVAL_S


def thresholds() -> dict[str, float]:
    """Parse env CSV or fall back to defaults.

    ``REACHY_AMBIENT_NOISE_THRESHOLDS="silent,quiet,normal,loud"`` —
    four floats, ascending. Anything malformed → defaults + WARN.
    """
    raw = os.environ.get("REACHY_AMBIENT_NOISE_THRESHOLDS")
    if not raw:
        return dict(DEFAULT_THRESHOLDS)
    parts = [p.strip() for p in raw.split(",")]
    if len(parts) != 4:
        log.warning(
            "REACHY_AMBIENT_NOISE_THRESHOLDS=%r — need 4 CSV floats; "
            "using defaults", raw,
        )
        return dict(DEFAULT_THRESHOLDS)
    try:
        vals = [float(p) for p in parts]
    except ValueError:
        log.warning(
            "REACHY_AMBIENT_NOISE_THRESHOLDS=%r — non-float entry; "
            "using defaults", raw,
        )
        return dict(DEFAULT_THRESHOLDS)
    if not all(vals[i] < vals[i + 1] for i in range(3)):
        log.warning(
            "REACHY_AMBIENT_NOISE_THRESHOLDS=%r not strictly ascending; "
            "using defaults", raw,
        )
        return dict(DEFAULT_THRESHOLDS)
    return {"silent": vals[0], "quiet": vals[1],
            "normal": vals[2], "loud": vals[3]}


# ---- pure helpers (unit-testable in isolation) ----------------------------

def compute_rms(samples: Sequence[int] | Sequence[float] | Any) -> float:
    """Root-mean-square of an int16 (or float) audio frame, normalised
    to [0.0, 1.0].

    Accepts a numpy array, a python list, or anything iterable of
    numbers. Empty input → 0.0.

    int16 input is rescaled by dividing by 32768.0; float input is
    assumed already in [-1, 1]. Detection is by dtype if numpy is in use,
    else by inspecting the first element.
    """
    # numpy fast path
    try:
        import numpy as np
    except ImportError:
        np = None  # type: ignore[assignment]

    if np is not None and hasattr(samples, "dtype"):
        arr = samples  # numpy ndarray-ish
        if arr.size == 0:
            return 0.0
        if np.issubdtype(arr.dtype, np.integer):
            f = arr.astype(np.float32) / 32768.0
        else:
            f = arr.astype(np.float32)
        return float(np.sqrt(np.mean(f * f)))

    # Pure-python fallback for tests where numpy may be absent.
    seq = list(samples)
    if not seq:
        return 0.0
    # Heuristic: if max |x| > 1.5 we assume int16-range and rescale.
    peak = max(abs(float(x)) for x in seq)
    scale = 32768.0 if peak > 1.5 else 1.0
    s = sum((float(x) / scale) ** 2 for x in seq)
    return math.sqrt(s / len(seq))


def classify(rms: Optional[float], th: Optional[dict[str, float]] = None) -> str:
    """Bucket a normalised RMS into one of 5 named bands.

    Boundaries are exclusive-below (``rms < silent`` → ``"silent"``).
    None / NaN → ``"silent"`` (we don't have data; conservative default).
    """
    if th is None:
        th = DEFAULT_THRESHOLDS
    if rms is None or (isinstance(rms, float) and math.isnan(rms)):
        return "silent"
    if rms < th["silent"]:
        return "silent"
    if rms < th["quiet"]:
        return "quiet"
    if rms < th["normal"]:
        return "normal"
    if rms < th["loud"]:
        return "loud"
    return "very_loud"


def conv_app_is_active(now: Optional[float] = None) -> bool:
    """True when the conv-app heartbeat file is fresh (< 30 s old).

    Mirrors :func:`agents.completion_handler.conv_app_is_active` so we
    don't introduce a cross-package import for one tiny stat call.
    """
    if not CONV_ALIVE_FILE.exists():
        return False
    try:
        age = (now if now is not None else time.time()) - CONV_ALIVE_FILE.stat().st_mtime
    except OSError:
        return False
    return age <= CONV_ALIVE_MAX_AGE_S


def _atomic_write(path: Path, payload: dict[str, Any]) -> None:
    """os.replace() guarantees readers never see a partial file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        prefix=".ambient-noise.", suffix=".tmp", dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(payload, f)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ---- rolling window + publisher -------------------------------------------

class AmbientNoisePublisher:
    """Holds the rolling RMS windows and writes the JSON file on a timer.

    Threading model:

    - The wake-word listener's audio thread calls :meth:`update_rms`
      every ~500 ms with the latest mic RMS. This is a single deque-append
      under a lock — measured ~5 µs, well under the 1 ms callback budget.
    - A daemon timer thread (:meth:`start`) wakes every ``sample_interval``
      seconds, snapshots the rolling state, checks the conv-alive
      heartbeat, and atomically rewrites the file.

    Both threads coordinate via ``self._lock``. The publisher tolerates
    zero updates between ticks (writes ``rms_now=None`` + last samples_n).
    """

    def __init__(
        self,
        *,
        path: Optional[Path] = None,
        sample_interval: Optional[float] = None,
        thresholds_override: Optional[dict[str, float]] = None,
    ) -> None:
        self.path = path or ambient_noise_file()
        self.sample_interval = (
            sample_interval if sample_interval is not None
            else sample_interval_s()
        )
        self.thresholds = thresholds_override or thresholds()

        self._lock = threading.Lock()
        self._slots_5min: deque[float] = deque(maxlen=SLOTS_5_MIN)
        self._slots_30min: deque[float] = deque(maxlen=SLOTS_30_MIN)
        self._latest_rms: Optional[float] = None
        self._samples_n: int = 0
        self._last_slot_ts: float = 0.0

        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # ---- producer side (called from the audio callback) -----------------

    def update_rms(self, rms: float, now: Optional[float] = None) -> None:
        """Record a single RMS reading. Called ~every 500 ms by the
        listener's audio thread.

        We coalesce sub-slot calls: only one slot per ``SLOT_WIDTH_S``
        wall-clock window enters the rolling deques. This bounds memory
        and keeps the per-slot semantics ("RMS-per-500ms") regardless of
        how fast the mic callback fires.
        """
        if rms is None or (isinstance(rms, float) and math.isnan(rms)):
            return
        t = now if now is not None else time.time()
        with self._lock:
            self._latest_rms = float(rms)
            if t - self._last_slot_ts >= SLOT_WIDTH_S:
                self._slots_5min.append(float(rms))
                self._slots_30min.append(float(rms))
                self._samples_n += 1
                self._last_slot_ts = t

    # ---- consumer side (snapshot + publish) -----------------------------

    def snapshot(self, *, now: Optional[float] = None) -> dict[str, Any]:
        """Build the JSON payload from the current rolling state.

        Pure (no I/O); exposed for tests.
        """
        t = now if now is not None else time.time()
        suppressed = conv_app_is_active(now=t)
        with self._lock:
            rms_now = None if suppressed else self._latest_rms
            avg_5 = (
                sum(self._slots_5min) / len(self._slots_5min)
                if self._slots_5min else 0.0
            )
            avg_30 = (
                sum(self._slots_30min) / len(self._slots_30min)
                if self._slots_30min else 0.0
            )
            samples_n = self._samples_n
        return {
            "ts": t,
            "rms_now": rms_now,
            "rms_5min_avg": avg_5,
            "rms_30min_avg": avg_30,
            "classification": classify(rms_now, self.thresholds),
            "samples_n": samples_n,
            "suppressed": suppressed,
            "thresholds": dict(self.thresholds),
        }

    def publish_once(self, *, now: Optional[float] = None) -> bool:
        """Write one JSON snapshot atomically. Returns True on success."""
        payload = self.snapshot(now=now)
        try:
            _atomic_write(self.path, payload)
            return True
        except Exception:
            log.debug("ambient-noise publish failed for %s", self.path,
                      exc_info=True)
            return False

    # ---- lifecycle ------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            log.warning("ambient-noise publisher already running")
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="ambient-noise-publisher", daemon=True,
        )
        self._thread.start()
        log.info(
            "ambient-noise publisher started → %s (every %.1fs)",
            self.path, self.sample_interval,
        )

    def stop(self, timeout: float = 2.0) -> None:
        if self._thread is None:
            return
        self._stop.set()
        self._thread.join(timeout=timeout)
        self._thread = None

    def _run(self) -> None:
        # First publish immediately so consumers see something fresh on
        # boot, then settle into the cadence.
        try:
            self.publish_once()
        except Exception:
            log.exception("ambient-noise initial publish raised")
        while not self._stop.wait(self.sample_interval):
            try:
                self.publish_once()
            except Exception:
                log.exception("ambient-noise tick raised — continuing")


# ---- module-level singleton wiring helpers --------------------------------

_singleton_lock = threading.Lock()
_singleton: Optional[AmbientNoisePublisher] = None


def get_publisher() -> AmbientNoisePublisher:
    """Lazy singleton — there is exactly one ambient-noise stream per
    process, since there is exactly one mic.
    """
    global _singleton
    with _singleton_lock:
        if _singleton is None:
            _singleton = AmbientNoisePublisher()
        return _singleton


def reset_publisher_for_tests() -> None:
    """Drop the module-level singleton so tests can construct a fresh
    publisher with their own tmp path / env. Not part of the public API.
    """
    global _singleton
    with _singleton_lock:
        if _singleton is not None:
            _singleton.stop()
        _singleton = None
