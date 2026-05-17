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
- ``REACHY_AMBIENT_NOISE_HISTORY_FILE`` — M50.5 rolling JSONL of every
  publish (default ``~/.local/state/reachy/ambient-noise-history.jsonl``).
  One line per publish: ``{ts, rms, classification, suppressed}``. Capped
  to the last 3600 entries (~5 h at 5 s cadence) — checked every tick,
  pruned via atomic tmp+rename when the line count crosses 4000 so the
  hot path stays a single appended line.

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

# M50.5 — rolling history JSONL cap. Default cadence is 5 s, so 3600
# entries is ~5 hours of time-series. We check the line count on every
# publish; only when it crosses HISTORY_PRUNE_TRIGGER (>4000) do we
# actually rewrite the file, keeping the last HISTORY_KEEP_AFTER_PRUNE
# (3600) lines. That makes the append O(1) amortised — the prune is the
# only O(n) step and only fires once every ~400 ticks (~33 minutes at 5s).
HISTORY_KEEP_AFTER_PRUNE = 3600
HISTORY_PRUNE_TRIGGER = 4000

# Conv-alive heartbeat contract (matches agents/completion_handler.py).
CONV_ALIVE_FILE = Path("/tmp/reachy-conv-alive")
CONV_ALIVE_MAX_AGE_S = 30.0


def ambient_noise_file() -> Path:
    """Resolve the active output path. Env-overridable for tests."""
    override = os.environ.get("REACHY_AMBIENT_NOISE_FILE")
    if override:
        return Path(override)
    return DEFAULT_FILE


def ambient_noise_history_file() -> Path:
    """Resolve the M50.5 rolling-history JSONL path.

    Delegates to ``state_paths.ambient_noise_history_path`` so the
    publisher + the ``/ambient_noise/history`` endpoint share one
    implementation and one env var
    (``REACHY_AMBIENT_NOISE_HISTORY_FILE``). Imported lazily so a
    ``state_paths`` import failure (e.g. during partial-install testing)
    can't break the publisher — the caller catches and degrades gracefully.
    """
    from ..state_paths import ambient_noise_history_path
    return ambient_noise_history_path()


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


# ---- M50.5 — rolling history JSONL ---------------------------------------

def _history_append_line(path: Path, line: str) -> None:
    """Append a single JSON line atomically. The line is written in one
    ``write()`` call under ``O_APPEND`` so concurrent readers/writers do
    not see torn payloads (POSIX guarantees a single ``write`` under
    O_APPEND is atomic up to PIPE_BUF; one ~80-byte JSON line is well
    under that). Creates the parent dir on first call.

    Always terminates the line with ``\\n`` regardless of whether the
    caller passed one — defensive: a half-written line at the tail is
    the classic JSONL footgun.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = line if line.endswith("\n") else line + "\n"
    # O_APPEND + single write keeps multi-process appenders honest. We
    # don't fsync per line — durability across a power loss is not worth
    # the wear on the Pi's SD card; the publisher rebuilds the trend on
    # every restart anyway and the snapshot file (which is fsync-light
    # too) carries the live state.
    fd = os.open(
        str(path),
        os.O_WRONLY | os.O_CREAT | os.O_APPEND,
        0o644,
    )
    try:
        os.write(fd, payload.encode("utf-8"))
    finally:
        os.close(fd)


def _history_line_count(path: Path) -> int:
    """Count newline-terminated lines without loading the whole file into
    memory. Returns 0 if the file is absent or unreadable.

    Counts bytes equal to ``\\n`` — fast (binary-mode) and correct for
    our writer that always terminates each line. A trailing partial line
    (e.g. crashed mid-write) is undercounted by 1, which is fine: the
    prune trigger has 400 lines of slack so we never trim too aggressively.
    """
    try:
        with open(path, "rb") as f:
            count = 0
            while True:
                chunk = f.read(65536)
                if not chunk:
                    return count
                count += chunk.count(b"\n")
    except FileNotFoundError:
        return 0
    except OSError:
        return 0


def _history_prune(path: Path, keep: int) -> int:
    """Truncate ``path`` to the last ``keep`` lines via atomic tmp+rename.

    Returns the number of lines kept (or 0 on any failure — the caller
    logs and carries on; an unprune-able history is annoying but not
    fatal).
    """
    try:
        with open(path, "rb") as f:
            lines = f.readlines()
    except FileNotFoundError:
        return 0
    if len(lines) <= keep:
        return len(lines)
    tail = lines[-keep:]
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        prefix=".ambient-noise-history.", suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "wb") as f:
            f.writelines(tail)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return len(tail)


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
        self.thresholds = thresholds_override or thresholds()
        # M50.5 — rolling history JSONL. Resolved lazily from
        # state_paths.ambient_noise_history_path() when no explicit path
        # was passed, so test monkeypatches of XDG_STATE_HOME or
        # REACHY_AMBIENT_NOISE_HISTORY_FILE take effect even when the
        # publisher is built before env is set.
        if history_path is not None:
            self.history_path: Optional[Path] = history_path
        else:
            try:
                self.history_path = ambient_noise_history_file()
            except Exception:
                # Defensive: an unreachable XDG dir should NOT take the
                # snapshot publisher down — we just skip the JSONL.
                log.warning(
                    "ambient-noise history path unresolvable; "
                    "history-append disabled", exc_info=True,
                )
                self.history_path = None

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
        """Write one JSON snapshot atomically AND append one history line.

        Two writes per tick:

        1. The snapshot — atomic tmp+rename of the JSON blob (existing
           contract, consumers read it as a whole-file).
        2. The M50.5 history line — single ``write()`` under ``O_APPEND``
           to the JSONL. Failure here is non-fatal (logs DEBUG and the
           snapshot is still considered a success) because the time-series
           is observability; the live snapshot is the contract.

        Both happen on the publisher's OWN timer thread, never on the
        audio callback — the audio thread's <0.1 ms-per-sample budget is
        preserved.
        """
        payload = self.snapshot(now=now)
        try:
            _atomic_write(self.path, payload)
        except Exception:
            log.debug("ambient-noise publish failed for %s", self.path,
                      exc_info=True)
            return False
        # History append is best-effort and isolated from the snapshot's
        # success signal — a broken history file must never block the
        # live-snapshot contract.
        self._append_history(payload)
        return True

    def _append_history(self, payload: dict[str, Any]) -> None:
        """Best-effort: append one ``{ts, rms, classification, suppressed}``
        line and prune when the file grows past HISTORY_PRUNE_TRIGGER.

        Why this is the right shape:

        - We drop the rolling averages — they're derived from `rms` and
          would just bloat the file (and they're already in the snapshot).
        - We drop `thresholds` — they live in the snapshot and the
          /ambient_noise/history endpoint re-attaches the current ones
          so the chart can re-render bands without per-line repetition.
        - We KEEP `suppressed` so the UI can render gaps where the conv
          app owned the mic (instead of misreading them as silence).
        """
        if self.history_path is None:
            return
        line = json.dumps({
            "ts": payload.get("ts"),
            "rms": payload.get("rms_now"),  # may be None when suppressed
            "classification": payload.get("classification"),
            "suppressed": bool(payload.get("suppressed", False)),
        })
        try:
            _history_append_line(self.history_path, line)
        except Exception:
            log.debug(
                "ambient-noise history append failed for %s",
                self.history_path, exc_info=True,
            )
            return
        # Prune check is amortised O(1): we only count lines, and only
        # rewrite the file when count > HISTORY_PRUNE_TRIGGER. At the
        # default 5 s cadence + 3600-keep / 4000-trigger spread, the
        # prune runs once every ~33 minutes.
        try:
            n = _history_line_count(self.history_path)
            if n > HISTORY_PRUNE_TRIGGER:
                kept = _history_prune(self.history_path, HISTORY_KEEP_AFTER_PRUNE)
                log.info(
                    "ambient-noise history pruned: %d -> %d lines (%s)",
                    n, kept, self.history_path,
                )
        except Exception:
            log.debug("ambient-noise history prune failed", exc_info=True)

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
