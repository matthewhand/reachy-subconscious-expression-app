"""M66 — primitive recency anti-repetition.

Tracks WHEN each primitive actually fired and deprioritises recent +
frequent picks so the subconscious stops looping the same dance/emotion.
Selection sites (``PrimitiveRegistry.pick_for_intent`` /
``pick_for_mood``, the notification drainer's mood/category picks, the
intro ``random_pool`` mode) consult this store and do a weighted-random
draw instead of a uniform one; the motion executor feeds it on every
successfully played stage.

Why file-backed (vs in-process): the recorder lives in the subconscious
body service, but the WebUI sidecar runs in a SEPARATE process (separate
systemd units — see motor_state.py) and must (a) surface the live decayed
weights for transparency (``GET /primitives/recency``) and (b) show the
same weighting in ``POST /express/preview``. Same contract as
motor_state.py: one small JSON blob, atomic ``os.replace()`` writes so
torn reads are impossible, best-effort everywhere. It lives on tmpfs
(``/tmp``) deliberately — recency is minutes-scale state, reboot loss is
correct behaviour, and per-play writes must not wear the SD card (same
call as the M50.5 ambient-noise history; see state_paths.py).

Decay model (all tunables env-read at call time, no restart needed):

* Each fire of primitive ``name`` at time ``t`` contributes
  ``0.5 ** ((now - t) / window)`` to that name's *recency load* — i.e. a
  fire is worth 1.0 the moment it happens and halves every ``window``
  seconds (``REACHY_RECENCY_WINDOW_S``, default 600).
* A name's selection weight is ``base * penalty ** load``
  (``REACHY_RECENCY_PENALTY``, default 0.25): one just-played fire cuts
  the weight to a quarter, two stack to a sixteenth, and the cut fades
  as the fires age out. Weights are floored at ``MIN_WEIGHT`` so a name
  is NEVER hard-excluded — a tiny pool with one match always fires.
* Ring buffers are PER KIND ("dance" / "emotion"), capped per name and
  pruned by age, so the file stays tiny forever.

``REACHY_RECENCY_ENABLED=0`` switches the whole layer off: recording
no-ops and every weight collapses to ``base`` (uniform draw — the exact
pre-M66 behaviour).
"""

from __future__ import annotations

import json
import logging
import os
import random as _random
import tempfile
import time
from pathlib import Path
from typing import Callable, Iterable, Sequence

log = logging.getLogger("recency")


# Default contract path. tmpfs by design (see module docstring).
DEFAULT_RECENCY_FILE = Path("/tmp/reachy-primitive-recency.json")

ENV_FILE = "REACHY_RECENCY_FILE"          # full path override (tests)
ENV_WINDOW = "REACHY_RECENCY_WINDOW_S"    # half-life seconds (default 600)
ENV_PENALTY = "REACHY_RECENCY_PENALTY"    # weight multiplier per unit load
ENV_ENABLED = "REACHY_RECENCY_ENABLED"    # "0"/"false"/... disables

DEFAULT_WINDOW_S = 600.0
DEFAULT_PENALTY = 0.25

# Per-(kind, name) ring-buffer cap. 8 timestamps is plenty: at the floor
# below, 8 fresh fires already crush a weight to ~penalty**8 ≈ 1.5e-5.
MAX_TIMESTAMPS_PER_NAME = 8

# Entries older than this many half-lives contribute < 0.4% load each —
# pruned at record time so the file never grows unboundedly.
PRUNE_AFTER_HALF_LIVES = 8.0

# Positive floor so a weighted draw can never hard-exclude a candidate.
MIN_WEIGHT = 1e-6

KINDS = ("dance", "emotion")


# ---- env tunables (read at call time, garbage-tolerant) -------------------

def recency_file() -> Path:
    """Resolve the active store path. Env-overridable for tests."""
    override = os.environ.get(ENV_FILE)
    if override:
        return Path(override)
    return DEFAULT_RECENCY_FILE


def window_s() -> float:
    """Decay half-life in seconds. Garbage / non-positive → default."""
    raw = (os.environ.get(ENV_WINDOW) or "").strip()
    if not raw:
        return DEFAULT_WINDOW_S
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_WINDOW_S
    return val if val > 0 else DEFAULT_WINDOW_S


def penalty() -> float:
    """Per-unit-load weight multiplier, clamped into (0, 1]. Garbage → default."""
    raw = (os.environ.get(ENV_PENALTY) or "").strip()
    if not raw:
        return DEFAULT_PENALTY
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_PENALTY
    if not (0.0 < val <= 1.0):
        return DEFAULT_PENALTY
    return val


def enabled() -> bool:
    """REACHY_RECENCY_ENABLED=0/false/no/off disables; anything else is on."""
    raw = (os.environ.get(ENV_ENABLED) or "").strip().lower()
    return raw not in ("0", "false", "no", "off")


# ---- the store -------------------------------------------------------------

def _empty_data() -> dict:
    return {kind: {} for kind in KINDS}


class RecencyStore:
    """File-backed per-kind ring buffer of primitive fire timestamps.

    ``path=None`` re-resolves :func:`recency_file` on every operation so a
    monkeypatched env var takes effect immediately (house style — see
    motor_state.state_file()). ``clock`` is injectable for deterministic
    tests; production uses wall-clock ``time.time`` because the file
    outlives any single process (monotonic clocks don't cross processes).

    Every public method is best-effort: I/O or parse failures degrade to
    "no recency knowledge" (uniform weights) and NEVER raise into a motion
    or request path.
    """

    def __init__(self, path: Path | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self._path = path
        self._clock = clock

    # -- plumbing ----------------------------------------------------------

    def _resolve_path(self) -> Path:
        return self._path if self._path is not None else recency_file()

    def _now(self, now: float | None) -> float:
        return float(now) if now is not None else float(self._clock())

    def _read(self) -> dict:
        """Best-effort read; missing/corrupt/foreign-shaped file → empty."""
        p = self._resolve_path()
        try:
            if not p.exists():
                return _empty_data()
            data = json.loads(p.read_text())
        except Exception:
            log.debug("recency read failed (non-fatal)", exc_info=True)
            return _empty_data()
        if not isinstance(data, dict):
            return _empty_data()
        out = _empty_data()
        for kind in KINDS:
            per_kind = data.get(kind)
            if not isinstance(per_kind, dict):
                continue
            for name, stamps in per_kind.items():
                if not isinstance(name, str) or not isinstance(stamps, list):
                    continue
                clean = [float(t) for t in stamps
                         if isinstance(t, (int, float))]
                if clean:
                    out[kind][name] = clean
        return out

    def _write(self, data: dict) -> None:
        """Atomic write via tempfile + os.replace (motor_state pattern)."""
        p = self._resolve_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(p.parent), prefix=p.name, suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(data, f)
            os.replace(tmp_name, p)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    @staticmethod
    def _prune(stamps: list[float], now: float, half_life: float) -> list[float]:
        """Drop aged-out stamps, keep the newest MAX_TIMESTAMPS_PER_NAME."""
        horizon = now - PRUNE_AFTER_HALF_LIVES * half_life
        live = sorted(t for t in stamps if t > horizon)
        return live[-MAX_TIMESTAMPS_PER_NAME:]

    # -- recording ----------------------------------------------------------

    def record(self, name: str, kind: str, now: float | None = None) -> None:
        """Note that ``name`` (of ``kind``) just fired. Best-effort, never raises.

        No-ops when the layer is disabled or ``kind`` is not a known kind.
        Prunes aged-out stamps across the whole store on the way through so
        the file self-cleans without a dedicated sweeper.
        """
        if not enabled():
            return
        if kind not in KINDS or not name:
            return
        try:
            ts = self._now(now)
            half_life = window_s()
            data = self._read()
            stamps = data[kind].get(name, [])
            stamps.append(ts)
            data[kind][name] = stamps
            for k in KINDS:
                pruned: dict[str, list[float]] = {}
                for n, st in data[k].items():
                    keep = self._prune(st, ts, half_life)
                    if keep:
                        pruned[n] = keep
                data[k] = pruned
            self._write(data)
        except Exception:
            log.debug("recency record failed (non-fatal)", exc_info=True)

    # -- weighting ----------------------------------------------------------

    @staticmethod
    def _load_from(data: dict, name: str, kind: str | None,
                   now: float, half_life: float) -> float:
        kinds = (kind,) if kind in KINDS else KINDS
        total = 0.0
        for k in kinds:
            for t in data.get(k, {}).get(name, []):
                age = now - t
                if age < 0:
                    age = 0.0  # clock skew tolerance: future stamps count as "just now"
                total += 0.5 ** (age / half_life)
        return total

    def load(self, name: str, kind: str | None = None,
             now: float | None = None) -> float:
        """Decayed recency load for ``name`` (summed across kinds if None)."""
        try:
            ts = self._now(now)
            return self._load_from(self._read(), name, kind, ts, window_s())
        except Exception:
            log.debug("recency load failed (non-fatal)", exc_info=True)
            return 0.0

    def weight(self, name: str, kind: str | None = None, base: float = 1.0,
               now: float | None = None) -> float:
        """Recency-decayed selection weight: ``base * penalty ** load``,
        floored at MIN_WEIGHT so nothing is ever hard-excluded."""
        if not enabled():
            return base
        ld = self.load(name, kind=kind, now=now)
        try:
            w = base * (penalty() ** ld)
        except OverflowError:
            w = 0.0
        return max(w, MIN_WEIGHT)

    def weights(self, names: Iterable[str], kind: str | None = None,
                now: float | None = None) -> list[float]:
        """Vector form of :meth:`weight` — ONE file read for the batch."""
        names = list(names)
        if not enabled():
            return [1.0] * len(names)
        try:
            ts = self._now(now)
            data = self._read()
            half_life = window_s()
            pen = penalty()
            out = []
            for n in names:
                ld = self._load_from(data, n, kind, ts, half_life)
                try:
                    w = pen ** ld
                except OverflowError:
                    w = 0.0
                out.append(max(w, MIN_WEIGHT))
            return out
        except Exception:
            log.debug("recency weights failed (non-fatal)", exc_info=True)
            return [1.0] * len(names)

    def weighted_choice(self, names: Sequence[str], kind: str | None = None,
                        rng: _random.Random | None = None,
                        now: float | None = None) -> str | None:
        """One recency-weighted random draw from ``names``.

        Returns None on an empty sequence. Weighted-RANDOM, not argmax — a
        recently-played name keeps a (small) chance, and a pool of one
        always fires regardless of its load. Falls back to a uniform draw
        on any internal failure; never raises for a non-empty sequence.
        """
        pool = list(names)
        if not pool:
            return None
        if len(pool) == 1:
            return pool[0]
        r = rng or _random
        try:
            w = self.weights(pool, kind=kind, now=now)
            return r.choices(pool, weights=w, k=1)[0]
        except Exception:
            log.debug("recency weighted_choice failed; uniform fallback",
                      exc_info=True)
            return r.choice(pool)

    # -- transparency (WebUI) ------------------------------------------------

    def snapshot(self, now: float | None = None) -> dict:
        """Read-only view for ``GET /primitives/recency``.

        Returns config + one entry per recorded (kind, name) with its fire
        count, age of the newest fire, decayed load and resulting weight —
        sorted most-penalised first so the UI's top rows answer "what is
        the robot tired of?".
        """
        ts = self._now(now)
        half_life = window_s()
        pen = penalty()
        entries: list[dict] = []
        data = self._read()
        for kind in KINDS:
            for name, stamps in data[kind].items():
                ld = self._load_from(data, name, kind, ts, half_life)
                try:
                    w = pen ** ld
                except OverflowError:
                    w = 0.0
                entries.append({
                    "name": name,
                    "kind": kind,
                    "fires": len(stamps),
                    "last_fired_ago_s": round(max(ts - max(stamps), 0.0), 3),
                    "load": round(ld, 4),
                    "weight": round(max(w, MIN_WEIGHT), 6),
                })
        entries.sort(key=lambda e: (e["weight"], e["name"]))
        return {
            "enabled": enabled(),
            "window_s": half_life,
            "penalty": pen,
            "count": len(entries),
            "entries": entries,
        }


# ---- module-level conveniences ---------------------------------------------

# Lazy singleton, same shape as primitives.default_registry(). Path + env
# tunables are still resolved per call, so tests that monkeypatch the env
# never need to reset this.
_default: RecencyStore | None = None


def default_store() -> RecencyStore:
    global _default
    if _default is None:
        _default = RecencyStore()
    return _default


def weighted_pick(names: Sequence[str], kind: str | None = None,
                  rng: _random.Random | None = None) -> str | None:
    """Convenience for call sites that just want ONE safe weighted draw.

    Never raises: any failure (including an import-cycle surprise) degrades
    to a uniform draw; empty input → None.
    """
    try:
        return default_store().weighted_choice(names, kind=kind, rng=rng)
    except Exception:
        log.debug("weighted_pick failed; uniform fallback", exc_info=True)
        seq = list(names)
        if not seq:
            return None
        return (rng or _random).choice(seq)


def record_fire(name: str, kind: str) -> None:
    """Convenience recorder for the motion executor. Never raises."""
    try:
        default_store().record(name, kind)
    except Exception:
        log.debug("record_fire failed (non-fatal)", exc_info=True)
