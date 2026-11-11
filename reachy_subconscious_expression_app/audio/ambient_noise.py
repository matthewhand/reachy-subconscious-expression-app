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
        "thresholds": {"silent": 0.005, "quiet": 0.025,
                       "normal": 0.08, "loud": 0.16}
    }

Env knobs:

- ``REACHY_AMBIENT_NOISE_FILE`` — output path (default
  ``/tmp/reachy-ambient-noise.json``).
- ``REACHY_AMBIENT_NOISE_SAMPLE_S`` — publish cadence (default 5.0).
- ``REACHY_AMBIENT_NOISE_THRESHOLDS`` — CSV
  ``"silent,quiet,normal,loud"`` (default ``"0.005,0.025,0.08,0.16"``).
- ``REACHY_AMBIENT_NOISE_HISTORY_FILE`` — M50.5 in-memory history
  snapshot path (default ``/tmp/reachy-ambient-noise-history.json``).
  The publisher keeps a time-windowed in-memory deque
  (``HISTORY_WINDOW_S``, 1 h) with ``HISTORY_MAXLEN`` as a safety cap,
  and rewrites the remaining deque to this file every tick (atomic
  tmp+rename of a JSON blob — NOT an append-JSONL). The default lives
  on tmpfs (RAM-backed) so steady rewrites do not wear the SD card.
  History starts fresh on publisher-process restart — accepted
  tradeoff per user correction 2026-05-17 ("the serverside should
  just be in memory i dont need it wearing out the disk for this").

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

from ..core.ephemeral_paths import default_for, path_for
from ..core.state_paths import persistent_path

log = logging.getLogger("ambient-noise")


# ---- env-overridable knobs ------------------------------------------------

DEFAULT_FILE = default_for("ambient_noise")
DEFAULT_SAMPLE_INTERVAL_S = 5.0
# Lowered 2026-06-06 (operator: "make it more sensitive") — roughly half the
# previous edges (was 0.01/0.05/0.15/0.30), so a given room sound now registers
# as a louder class (e.g. an rms of 0.10 reads "loud" instead of "normal").
# This can increase "random" antenna movements / auto-quiet triggers if the
# room has steady background (fans, HVAC, distant speech). Use the Signals
# editor or REACHY_AMBIENT_NOISE_THRESHOLDS to raise them if noisy.
# Each value is the rms at/above which we LEAVE that band for the next one up.
# Operator-overridable live via the Signals noise-classification editor (a
# persisted file or env still take precedence over these defaults).
DEFAULT_THRESHOLDS = {
    "silent": 0.005,
    "quiet": 0.025,
    "normal": 0.08,
    "loud": 0.16,
}
# Per-sample slot width: every ~500 ms of mic audio collapses into one
# RMS value that goes into the rolling deques. 5 min = 600 slots, 30 min
# = 3600 slots.
SLOT_WIDTH_S = 0.5
SLOTS_5_MIN = int(5 * 60 / SLOT_WIDTH_S)    # 600
SLOTS_30_MIN = int(30 * 60 / SLOT_WIDTH_S)  # 3600

# M50.5 — in-memory history. Default cadence is 5 s. Issue #46 item 2:
# age entries out by HISTORY_WINDOW_S (1 h, the /ambient_noise/history
# default) so the snapshot rewrite stays time-bounded instead of
# growing to HISTORY_MAXLEN (3600 ≈ 5 h) and rewriting ~250 KB forever.
# HISTORY_MAXLEN remains a safety cap if the cadence is faster than 5 s.
# Default path is tmpfs (/tmp/reachy-ambient-noise-history.json) so the
# rewrite never touches the SD card (user correction 2026-05-17).
HISTORY_MAXLEN = 3600
HISTORY_WINDOW_S = 3600.0

# Default M50.5 in-memory history snapshot path. /tmp is tmpfs (RAM-
# backed) on the Pi, so rewriting ~70 KB of JSON every 5 s here is
# zero-wear on the SD card. Env-overridable for tests via
# REACHY_AMBIENT_NOISE_HISTORY_FILE.
DEFAULT_HISTORY_FILE = default_for("ambient_noise_history")

# Conv-alive heartbeat contract (matches agents/completion_handler.py).
# Registry: ephemeral_paths "conv_alive" / REACHY_CONV_ALIVE_FILE.
CONV_ALIVE_FILE = path_for("conv_alive")
CONV_ALIVE_MAX_AGE_S = 30.0


def ambient_noise_file() -> Path:
    """Resolve the active output path. Env-overridable for tests."""
    return path_for("ambient_noise")


def ambient_noise_history_file() -> Path:
    """Resolve the M50.5 in-memory history snapshot path.

    Env-overridable via ``REACHY_AMBIENT_NOISE_HISTORY_FILE`` so tests
    can redirect the per-tick snapshot rewrite to a tmp dir, and the
    publisher + the ``/ambient_noise/history`` endpoint share one
    implementation (they cannot drift). Default
    ``/tmp/reachy-ambient-noise-history.json`` is tmpfs/RAM-backed on
    the Pi — zero SD card wear per user correction 2026-05-17.
    """
    return path_for("ambient_noise_history")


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


# The four boundary names, ascending. Four boundaries => five classes
# (silent < quiet < normal < loud < very_loud).
_THRESHOLD_KEYS = ("silent", "quiet", "normal", "loud")


def _thresholds_file() -> Path:
    """Persistent file holding operator-edited thresholds (survives reboot).

    Resolved lazily (env-overridable) so the dashboard editor and the
    publisher — two processes — agree on one path, and tests can isolate it.
    """
    return persistent_path("REACHY_AMBIENT_NOISE_THRESHOLDS_FILE",
                           "ambient-noise-thresholds")


def _valid_thresholds(vals: Sequence[float]) -> bool:
    """Four values, strictly ascending, each in [0, 1]."""
    return (
        len(vals) == 4
        and all(0.0 <= v <= 1.0 for v in vals)
        and all(vals[i] < vals[i + 1] for i in range(3))
    )


def _thresholds_from_file() -> Optional[dict[str, float]]:
    """Read the persistent (UI-edited) thresholds, or None if absent/invalid."""
    try:
        data = json.loads(_thresholds_file().read_text())
        vals = [float(data[k]) for k in _THRESHOLD_KEYS]
    except (FileNotFoundError, OSError, ValueError, TypeError, KeyError):
        return None
    if not _valid_thresholds(vals):
        return None
    return dict(zip(_THRESHOLD_KEYS, vals))


def thresholds() -> dict[str, float]:
    """Active classification thresholds, in precedence order:

    1. The persistent (dashboard-edited) file — so a UI change takes effect
       live, on the publisher's next tick, and survives a reboot.
    2. ``REACHY_AMBIENT_NOISE_THRESHOLDS="silent,quiet,normal,loud"`` env CSV
       (four ascending floats).
    3. ``DEFAULT_THRESHOLDS``.

    Anything malformed at a given level falls through to the next + WARNs.
    """
    from_file = _thresholds_from_file()
    if from_file is not None:
        return from_file

    raw = os.environ.get("REACHY_AMBIENT_NOISE_THRESHOLDS")
    if not raw:
        return dict(DEFAULT_THRESHOLDS)
    parts = [p.strip() for p in raw.split(",")]
    if len(parts) != 4:
        log.warning("REACHY_AMBIENT_NOISE_THRESHOLDS=%r — need 4 CSV floats; "
                    "using defaults", raw)
        return dict(DEFAULT_THRESHOLDS)
    try:
        vals = [float(p) for p in parts]
    except ValueError:
        log.warning("REACHY_AMBIENT_NOISE_THRESHOLDS=%r — non-float entry; "
                    "using defaults", raw)
        return dict(DEFAULT_THRESHOLDS)
    if not all(vals[i] < vals[i + 1] for i in range(3)):
        log.warning("REACHY_AMBIENT_NOISE_THRESHOLDS=%r not strictly ascending; "
                    "using defaults", raw)
        return dict(DEFAULT_THRESHOLDS)
    return dict(zip(_THRESHOLD_KEYS, vals))


def set_thresholds(values: dict[str, float]) -> bool:
    """Persist operator-edited thresholds (atomic write). Returns success.

    Validates the four named keys are present, strictly ascending, each in
    [0, 1]. The publisher re-reads them on its next tick (live) and they
    survive a reboot. A malformed request is rejected (False), leaving the
    prior file untouched.
    """
    try:
        vals = [float(values[k]) for k in _THRESHOLD_KEYS]
    except (KeyError, TypeError, ValueError):
        return False
    if not _valid_thresholds(vals):
        return False
    payload = dict(zip(_THRESHOLD_KEYS, vals))
    p = _thresholds_file()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + f".tmp.{os.getpid()}")
        with open(tmp, "w", encoding="utf-8") as _f:
            _f.write(json.dumps(payload))
            _f.flush()
            os.fsync(_f.fileno())
        os.replace(tmp, p)
        log.info("ambient thresholds updated: %s", payload)
        return True
    except OSError:
        log.warning("set_thresholds: write to %s failed", p, exc_info=True)
        return False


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

    NOTE on "false positives" / jitter: this fn is deliberately memoryless.
    Anti-flip hysteresis lives in consumers:
      - AntennaListener._commit() + band_debounce() (default now 3)
      - auto-quiet uses rms_5min_avg (smoothed)
      - motion_executor uses relative + stale checks
    Raising the published thresholds (via Signals UI or
    REACHY_AMBIENT_NOISE_THRESHOLDS) is the direct way to make the
    room sound "quieter" to the whole system.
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
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ---- M50.5 — in-memory history snapshot ----------------------------------

def _atomic_write_history(path: Path, payload: list[dict[str, Any]]) -> None:
    """Atomically rewrite the full in-memory history deque to ``path``.

    Same tmp+rename pattern as :func:`_atomic_write` (readers never see
    a torn blob). The whole deque goes out as a JSON array — at 3600
    entries of ~80 bytes each this is ~300 KB max, rewritten every 5 s,
    landing on tmpfs (RAM, not the SD card) by default. Aged to
    HISTORY_WINDOW_S so the rewrite size stays stable (#46 item 2).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        prefix=".ambient-noise-history.", suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(payload, f)
            f.flush()
            os.fsync(f.fileno())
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
        history_path: Optional[Path] = None,
    ) -> None:
        self.path = path or ambient_noise_file()
        self.sample_interval = (
            sample_interval if sample_interval is not None
            else sample_interval_s()
        )
        # Keep the explicit override (if any) so publish_once can live-refresh
        # the thresholds from the persistent file ONLY when none was injected.
        self._thresholds_override = thresholds_override
        self.thresholds = thresholds_override or thresholds()
        # M50.5 — in-memory history snapshot path. Resolved lazily so a
        # test monkeypatch of REACHY_AMBIENT_NOISE_HISTORY_FILE takes
        # effect even when the publisher is built before env is set.
        if history_path is not None:
            self.history_path: Optional[Path] = history_path
        else:
            try:
                self.history_path = ambient_noise_history_file()
            except Exception:
                # Defensive: an unreachable path resolver should NOT
                # take the snapshot publisher down — we just skip the
                # per-tick history snapshot rewrite. The in-memory
                # deque keeps filling so an in-process reader still works.
                log.warning(
                    "ambient-noise history path unresolvable; "
                    "tmpfs history-snapshot rewrite disabled",
                    exc_info=True,
                )
                self.history_path = None

        self._lock = threading.Lock()
        self._slots_5min: deque[float] = deque(maxlen=SLOTS_5_MIN)
        self._slots_30min: deque[float] = deque(maxlen=SLOTS_30_MIN)
        self._latest_rms: Optional[float] = None
        self._samples_n: int = 0
        self._last_slot_ts: float = 0.0

        # M50.5 in-memory history (replaces the original SD-card-resident
        # JSONL per user correction 2026-05-17 "the serverside should
        # just be in memory i dont need it wearing out the disk for
        # this"). Each entry: {ts, rms, classification, suppressed}.
        # Time-pruned deque + maxlen safety cap. O(1) appends, O(n)
        # snapshot copy under the lock — n is the window, not 5 h.
        self._history: deque[dict[str, Any]] = deque(maxlen=HISTORY_MAXLEN)
        # Reader lock for the deque. Writes happen on the timer thread
        # in publish_once(); reads happen on whatever thread calls
        # history_snapshot() (typically the FastAPI worker thread when
        # the /ambient_noise/history endpoint fires).
        self._history_lock = threading.Lock()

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
        """Write one JSON snapshot atomically AND refresh the in-memory
        history deque + its tmpfs snapshot file.

        Two writes per tick:

        1. The snapshot — atomic tmp+rename of the live-point JSON blob
           (existing M50.1 contract, consumers read it as a whole-file).
        2. The M50.5 history — append one entry, drop rows older than
           ``HISTORY_WINDOW_S``, then atomic tmp+rename rewrite the
           remaining deque as a JSON array to ``self.history_path``
           (default tmpfs; zero SD wear). Failure here is non-fatal
           (logs DEBUG and the snapshot is still considered a success)
           because the time-series is observability; the live snapshot
           is the contract.

        Both happen on the publisher's OWN timer thread, never on the
        audio callback — the audio thread's <0.1 ms-per-sample budget is
        preserved.
        """
        # Live-refresh thresholds: a dashboard edit lands in the persistent
        # file and takes effect on this next tick (unless an explicit override
        # was injected — tests / advanced callers). snapshot() stays pure.
        if self._thresholds_override is None:
            self.thresholds = thresholds()
        payload = self.snapshot(now=now)
        try:
            _atomic_write(self.path, payload)
        except Exception:
            log.debug("ambient-noise publish failed for %s", self.path,
                      exc_info=True)
            return False
        # History maintenance is best-effort and isolated from the
        # snapshot's success signal — a broken history file must never
        # block the live-snapshot contract.
        self._record_history(payload, now=now)
        return True

    def _record_history(
        self, payload: dict[str, Any], *, now: Optional[float] = None,
    ) -> None:
        """Append one ``{ts, rms, classification, suppressed}`` entry to
        the in-memory deque, drop rows older than ``HISTORY_WINDOW_S``,
        and rewrite the tmpfs snapshot file with the remaining deque.

        Why this is the right shape:

        - We drop the rolling averages — they're derived from `rms` and
          would just bloat the snapshot (and they're already in the
          live-point file).
        - We drop `thresholds` — they live in the live-point snapshot
          and the /ambient_noise/history endpoint re-attaches the
          current ones so the chart can re-render bands without
          per-entry repetition.
        - We KEEP `suppressed` so the UI can render gaps where the conv
          app owned the mic (instead of misreading them as silence).
        """
        entry = {
            "ts": payload.get("ts"),
            "rms": payload.get("rms_now"),  # may be None when suppressed
            "classification": payload.get("classification"),
            "suppressed": bool(payload.get("suppressed", False)),
        }
        cutoff = (now if now is not None else time.time()) - HISTORY_WINDOW_S
        with self._history_lock:
            # Evict stale numeric rows first, then append. Pop only when
            # ts is numeric and older than the window — a missing/None ts
            # on a just-appended row must not be discarded (#144 Q).
            while self._history:
                oldest_ts = self._history[0].get("ts")
                if isinstance(oldest_ts, (int, float)) and oldest_ts < cutoff:
                    self._history.popleft()
                    continue
                break
            self._history.append(entry)
            # Snapshot under the same lock so the file we write matches
            # the deque a concurrent history_snapshot() reader would see.
            snapshot = list(self._history)
        if self.history_path is None:
            return
        try:
            _atomic_write_history(self.history_path, snapshot)
        except Exception:
            log.debug(
                "ambient-noise history snapshot write failed for %s",
                self.history_path, exc_info=True,
            )

    def history_snapshot(
        self, since_s: Optional[float] = None,
        *, now: Optional[float] = None,
    ) -> list[dict[str, Any]]:
        """Return a copy of the in-memory history deque, optionally
        filtered to entries with ``ts >= now - since_s``.

        ``since_s=None`` returns the full deque. Cheap (O(n) copy under
        the lock); the deque is time-windowed so n stays small.

        Exposed for in-process readers (tests, future same-process
        consumers). The cross-process ``/ambient_noise/history``
        endpoint reads the tmpfs snapshot file instead — see
        :func:`ambient_noise_history_file`.
        """
        cutoff = (
            ((now if now is not None else time.time()) - since_s)
            if since_s is not None else None
        )
        with self._history_lock:
            entries = list(self._history)
        if cutoff is None:
            return entries
        return [
            e for e in entries
            if isinstance(e.get("ts"), (int, float)) and e["ts"] >= cutoff
        ]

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
