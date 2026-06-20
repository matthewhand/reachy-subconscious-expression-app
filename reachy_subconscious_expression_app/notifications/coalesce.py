"""M21 fix — persistent + normalized coalesce state, content-hash
observability, and the coalesce-skip log throttle.

Split out of the M20 god-module (M52 refactor) — PURE re-org, no behaviour
change.

Pre-fix: a module-level dict keyed by (source, message) verbatim. Reset
on every subconscious restart; case-sensitive on source; whitespace-
sensitive on message; no protection against same-content-different-id
floods.

Post-fix: same dict shape but
  - keys are normalized: source.strip().lower() + message.strip();
  - state is loaded from / written to a JSON file so a flood pre-restart
    doesn't restart fresh (defends against MQTT-replay storms);
  - a parallel content-hash map gives observability across sources
    (long-message near-dupes from two HA sensors).

`COALESCE_STATE_FILE` is re-exported on the package; `_coalesce_state_file()`
reads it back through the package object so the existing
`monkeypatch.setattr(notif_mod, "COALESCE_STATE_FILE", p)` tests keep working.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

from .models import NotificationRequest, _REANNOUNCE_BACKOFF_S, log
from ..core.state_paths import persistent_path as _persistent_path


# File-backed coalesce state. Env-overridable for tests.
# M51: default lives in ~/.local/state/reachy/ rather than /tmp tmpfs.
COALESCE_STATE_FILE = _persistent_path(
    "REACHY_COALESCE_STATE_FILE", "coalesce-state.json"
)

# Cap on persisted entries beyond which we prune. Kept generous; the
# pruner sweeps anything older than max(coalesce_window) * 2.
_COALESCE_PRUNE_MAX_AGE_S = max(_REANNOUNCE_BACKOFF_S) * 2  # 1080s default


def _pkg():
    """Lazy package handle so `monkeypatch.setattr(notif_mod,
    "COALESCE_STATE_FILE", p)` is observed at call time. Falls back to this
    module's local constant during import-time hydration (before __init__
    has finished re-exporting onto the package)."""
    import reachy_subconscious_expression_app.notifications as _n
    return _n


def _coalesce_state_file() -> Path:
    """Indirection so tests can monkeypatch COALESCE_STATE_FILE between
    calls (or env-override via REACHY_COALESCE_STATE_FILE)."""
    return getattr(_pkg(), "COALESCE_STATE_FILE", COALESCE_STATE_FILE)


def _str_key(source_norm: str, message_norm: str) -> str:
    """Serialize a normalized (source, message) tuple to a single string
    for on-disk persistence. \\x1f (unit separator) avoids any plausible
    collision with characters appearing inside source or message."""
    return f"{source_norm}\x1f{message_norm}"


def _load_persisted_coalesce() -> dict[str, float]:
    """Best-effort load of the persisted coalesce dict. Returns {} on
    missing / unreadable / bad-JSON file. Never raises."""
    p = _coalesce_state_file()
    if not p.exists():
        return {}
    try:
        raw = p.read_text()
        data = json.loads(raw)
        if not isinstance(data, dict):
            return {}
        out: dict[str, float] = {}
        for k, v in data.items():
            try:
                out[str(k)] = float(v)
            except Exception:
                continue
        return out
    except Exception:
        return {}


def _within_prune_age(v: object, now: float) -> bool:
    """True if coalesce value ``v`` (a last-fired ts) is within the prune age.
    A non-numeric/garbage value returns False so it is evicted."""
    try:
        return (now - float(v)) <= _COALESCE_PRUNE_MAX_AGE_S
    except (TypeError, ValueError):
        return False


def _save_persisted_coalesce(state: dict) -> None:
    """Atomic write of the coalesce dict via tmp+rename. Best-effort:
    swallows all errors so a write failure can never crash the drainer.
    Also opportunistically prunes entries older than
    `_COALESCE_PRUNE_MAX_AGE_S` so the file doesn't grow unbounded."""
    p = _coalesce_state_file()
    try:
        now = time.time()
        # Prune stale keys from the LIVE dict IN PLACE (not just the on-disk
        # copy below) — the resident _COALESCE_STATE lives for the whole
        # subconscious process, so without this it leaked one entry per distinct
        # (source, message) forever. A bad/garbage value is also dropped.
        for _sk in [
            _sk for _sk, _sv in list(state.items())
            if not _within_prune_age(_sv, now)
        ]:
            state.pop(_sk, None)
        to_dump: dict[str, float] = {}
        for k, v in state.items():
            try:
                ts = float(v)
            except Exception:
                continue
            if (now - ts) > _COALESCE_PRUNE_MAX_AGE_S:
                continue
            if isinstance(k, tuple):
                ks = _str_key(*k)
            else:
                ks = str(k)
            to_dump[ks] = ts
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        with open(tmp, "w", encoding="utf-8") as _f:
            _f.write(json.dumps(to_dump))
            _f.flush()
            os.fsync(_f.fileno())
        tmp.replace(p)
    except Exception:
        log.debug("coalesce-state: persist failed", exc_info=True)


# Module-level coalesce state. A dict keyed by NORMALIZED (source, message)
# tuples → last_fired_at. Tests pass their own dict via the coalesce_state
# kwarg for isolation; production reads/writes the persisted file at the
# COALESCE_STATE_FILE path.
_COALESCE_STATE: dict[tuple[str, str], float] = {}
# Hydrate the module-level state once at import so a restart inherits the
# pre-restart window. Failures are silently swallowed (file may not exist).
try:
    for _k, _v in _load_persisted_coalesce().items():
        if "\x1f" in _k:
            _src, _msg = _k.split("\x1f", 1)
            _COALESCE_STATE[(_src, _msg)] = _v
except Exception:
    pass

# Content-hash dedupe (observability only). Maps content hash → (last_ts, id).
# A *different* id whose hash matches a recent entry triggers a WARN log
# but does NOT block delivery. Catches "same news from two HA sensors".
CONTENT_HASH_OBSERVE_WINDOW_S = 300.0   # 5 minutes
_CONTENT_HASH_STATE: dict[str, tuple[float, str]] = {}


def _content_hash(source: str, message: str) -> str:
    """SHA-256 truncated to 16 hex chars over normalized source+message.
    Stable + collision-resistant enough for cross-source observability."""
    h = hashlib.sha256()
    h.update((source + "\n" + message).encode("utf-8", errors="replace"))
    return h.hexdigest()[:16]


def _normalize_source(source: str | None) -> str:
    """Case-fold + strip the source for coalesce-key comparison."""
    return (source or "").strip().lower()


def _normalize_message(message: str) -> str:
    """Strip leading/trailing whitespace. Conservative: we deliberately do
    NOT collapse internal whitespace so "Power on at 3" doesn't collide
    with "Power on at 30"."""
    return (message or "").strip()


def _hash_key(req: NotificationRequest) -> tuple[str, str]:
    """Coalesce key. Post-fix: NORMALIZED (source, message) — case-fold
    the source, strip whitespace from both sides. This catches the
    `"Doorbell"` vs `"Doorbell "` and `"HA:foo"` vs `"ha:foo"` cases
    that escaped pre-fix."""
    return (_normalize_source(req.source), _normalize_message(req.message))


# ---- M21 fix — log throttle for coalesce-skip ----------------------------
#
# Pre-fix: every coalesce-skip emitted a separate INFO line. A flood of
# 50 identical notifications produced 50 lines, even though they were
# correctly collapsed to 1 spoken message. Operators reported "looks like
# the notification is repeating" purely from the log shape.
#
# Post-fix: the first skip for a key always logs at INFO. Subsequent
# skips within `_LOG_THROTTLE_WINDOW_S` are counted; we re-log at INFO
# every Nth (1, 10, 100, 1000, …). Outside the window, the counter resets.
# The cumulative count is included in the throttled line so nothing is
# silently swallowed.

_LOG_THROTTLE_WINDOW_S = 10.0
_COALESCE_LOG_STATE: dict[tuple[str, str], tuple[float, int]] = {}


def _should_log_coalesce_skip(key: tuple[str, str], *,
                              now: float | None = None) -> tuple[bool, int]:
    """Return (should_log_at_info, cumulative_count_in_window).

    The first skip in a fresh window always logs. After that, every 10th,
    100th, 1000th, etc. logs at INFO; the rest get demoted to DEBUG. The
    window resets after `_LOG_THROTTLE_WINDOW_S` of inactivity for the key.
    """
    n = now if now is not None else time.time()
    # Bounded growth: the log-throttle map gains a key per distinct (source,
    # message) and otherwise never evicts. Sweep stale keys only once it grows
    # past a cap, so the common path stays O(1).
    if len(_COALESCE_LOG_STATE) > 256:
        for _lk in [_lk for _lk, (_lts, _c) in list(_COALESCE_LOG_STATE.items())
                    if (n - _lts) > _LOG_THROTTLE_WINDOW_S]:
            _COALESCE_LOG_STATE.pop(_lk, None)
    prev = _COALESCE_LOG_STATE.get(key)
    if prev is None or (n - prev[0]) > _LOG_THROTTLE_WINDOW_S:
        _COALESCE_LOG_STATE[key] = (n, 1)
        return (True, 1)
    last_ts, count = prev
    count += 1
    _COALESCE_LOG_STATE[key] = (n, count)
    if count == 1:
        return (True, count)
    if count >= 10:
        threshold = 10
        while threshold * 10 <= count:
            threshold *= 10
        if count % threshold == 0:
            return (True, count)
    return (False, count)
