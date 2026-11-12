"""Read-only unified event feed for the /workspace Score pane (issue #68).

One small, failure-isolated aggregator over feeds that already exist; it adds
no new producer and writes nothing. Every event is normalised to::

    {"ts": float, "lane": "moves|sense|say|tools", "kind": str,
     "label": str, "dur": float | None}

Lanes and where they come from
------------------------------
* ``moves`` — the activity diary (every expression / dance actually played).
* ``sense`` — wake-word fires and guardian lifecycle transitions (via
  :mod:`.activations`), heard utterances (transcript feed, clipped) and noise
  bursts (ambient-noise history, coalesced).
* ``say``   — announced text from the transcript feed and delivered
  notifications (via :mod:`.activations`).
* ``tools`` — NO feed exists yet (conversation tool calls are not logged);
  the lane is reported in ``lanes_live`` as ``false`` so the UI labels it a
  preview instead of faking data.

Privacy: labels are clipped to 60 characters and carry nothing the
Conversation pane / Signals tab (family tier) does not already show. No audio.
The endpoint sits behind the same family-tier dependency as ``/transcript``.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Callable

log = logging.getLogger("webui")

DEFAULT_SINCE_S = 120.0
MAX_SINCE_S = 3600.0
DEFAULT_LIMIT = 200
MAX_LIMIT = 500
LABEL_MAX = 60
# Diary rows carry no duration; draw plausible bars (seconds).
_MOVE_DUR = {"dance": 8.0, "emotion": 4.0}
_QUIET_CLASSES = frozenset({"silent", "quiet", "normal", "unknown", ""})
_NOISE_GAP_S = 12.0


def _clip(text: Any, n: int = LABEL_MAX) -> str:
    s = " ".join(str(text if text is not None else "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _safe(fn: Callable[..., list[dict]], *a, **k) -> list[dict]:
    try:
        return fn(*a, **k) or []
    except Exception:  # noqa: BLE001 - one broken feed must never 500 the pane
        log.debug("events source %s failed (non-fatal)", getattr(fn, "__name__", fn),
                  exc_info=True)
        return []


def _moves(since_ts: float) -> list[dict]:
    from ..behaviours.activity_diary import read_activities
    out = []
    for e in read_activities(offset=0, limit=MAX_LIMIT)["entries"]:
        ts = e.get("ts")
        if not isinstance(ts, (int, float)) or ts < since_ts:
            continue
        kind = str(e.get("kind") or "emotion")
        out.append({"ts": float(ts), "lane": "moves", "kind": kind,
                    "label": _clip(e.get("primitive") or "move"),
                    "dur": _MOVE_DUR.get(kind, 4.0)})
    return out


def _activation_events(since_s: float) -> list[dict]:
    from .activations import merge_activations
    out = []
    for e in merge_activations(limit=MAX_LIMIT, since_s=since_s):
        kind = e.get("kind")
        ts = e.get("ts")
        if not isinstance(ts, (int, float)):
            continue
        if kind == "wake":
            out.append({"ts": float(ts), "lane": "sense", "kind": "wake",
                        "label": _clip((e.get("detail") or {}).get("model") or "wake word"),
                        "dur": None})
        elif kind == "state":
            out.append({"ts": float(ts), "lane": "sense", "kind": "state",
                        "label": _clip(e.get("label")), "dur": None})
        elif kind == "notify":
            out.append({"ts": float(ts), "lane": "say", "kind": "notify",
                        "label": _clip((e.get("detail") or {}).get("message")
                                       or e.get("label")),
                        "dur": 4.0})
        elif kind == "quiet":
            out.append({"ts": float(ts), "lane": "sense", "kind": "quiet",
                        "label": "auto-quiet", "dur": None})
    return out


def _transcript_events(since_s: float) -> list[dict]:
    from ..core import live_contracts
    out = []
    for e in live_contracts.read_transcript_events(since_s=since_s, limit=MAX_LIMIT):
        ts = e.get("ts")
        if not isinstance(ts, (int, float)):
            continue
        text = e.get("text")
        if text and e.get("role") == "assistant":
            out.append({"ts": float(ts), "lane": "say", "kind": "say",
                        "label": _clip(text), "dur": 5.0})
        elif text:
            out.append({"ts": float(ts), "lane": "sense", "kind": "voice",
                        "label": _clip(text), "dur": 3.0})
        if e.get("announce_text"):
            out.append({"ts": float(ts), "lane": "say", "kind": "say",
                        "label": _clip(e.get("announce_text")), "dur": 5.0})
    return out


def _noise_events(since_ts: float) -> list[dict]:
    from .routers.state import _ambient_noise_history_file, _read_ambient_history
    rows = _read_ambient_history(_ambient_noise_history_file(), since_ts)
    out: list[dict] = []
    cur = None
    for r in rows:
        cls = str(r.get("classification") or "").lower()
        ts = r.get("ts")
        if r.get("suppressed") or cls in _QUIET_CLASSES or not isinstance(ts, (int, float)):
            continue
        if cur and ts - cur["_last"] <= _NOISE_GAP_S:
            cur["_last"] = ts
            cur["dur"] = max(cur["dur"], ts - cur["ts"] + 5.0)
        else:
            cur = {"ts": float(ts), "lane": "sense", "kind": "noise",
                   "label": "noise · " + cls, "dur": 5.0, "_last": float(ts)}
            out.append(cur)
    for o in out:
        o.pop("_last", None)
    return out


def build_events(since_s: float = DEFAULT_SINCE_S, limit: int = DEFAULT_LIMIT,
                 *, now: float | None = None) -> dict:
    """Merged feed, oldest -> newest, bounded. Never raises."""
    now = time.time() if now is None else now
    since_s = max(1.0, min(float(since_s), MAX_SINCE_S))
    limit = max(1, min(int(limit), MAX_LIMIT))
    since_ts = now - since_s
    ev: list[dict] = []
    ev += _safe(_moves, since_ts)
    ev += _safe(_activation_events, since_s)
    ev += _safe(_transcript_events, since_s)
    ev += _safe(_noise_events, since_ts)
    ev = [e for e in ev if e["ts"] >= since_ts]
    ev.sort(key=lambda e: e["ts"])
    ev = ev[-limit:]
    return {
        "ts_now": now,
        "since_s": since_s,
        "count": len(ev),
        "lanes_live": {"moves": True, "sense": True, "say": True, "tools": False},
        "events": ev,
    }
