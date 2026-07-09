"""Operator-facing dual-audio status for Live chrome / Overview / Express.

Two independent sound stacks confuse operators when invisible:

1. **Announcement TTS** (subconscious speak / notify) — master gate, default OFF.
2. **Animation sidecars** — per-primitive SFX + ambient pick filter
   (all / silent / sound).

This module builds a small JSON payload for ``/state``, ``/ws/state`` header
chips, and any other consumer. Pure functions — unit-testable without HTTP.
"""

from __future__ import annotations

from typing import Any


def build_audio_status() -> dict[str, Any]:
    """Live dual-audio status. Never raises; degrades to safe defaults."""
    announce_on = False
    pick_filter = "all"
    counts: dict[str, int] = {
        "with_sound": 0,
        "silent": 0,
        "sound_disabled": 0,
        "total": 0,
    }
    try:
        from ..tts.gate import enabled as tts_enabled
        announce_on = bool(tts_enabled())
    except Exception:
        announce_on = False
    try:
        from ..expression import animation_audio as aa
        pick_filter = aa.pick_filter()
        # Never call aa.catalog() here — it builds full entry lists and used to
        # hit SDK move.get() per emotion, pegging the webui event loop so
        # /state and /ws/state stop answering. counts_summary is disk-cached.
        try:
            counts = dict(aa.counts_summary() or counts)
        except Exception:
            pass
    except Exception:
        pass

    # Short labels for chips
    tts_label = "tts on" if announce_on else "tts off"
    filt = str(pick_filter or "all")
    if filt == "silent":
        pick_label = "anim: silent"
    elif filt == "sound":
        pick_label = "anim: sound"
    else:
        pick_label = "anim: all"

    return {
        "announce_tts_enabled": announce_on,
        "announce_tts_label": tts_label,
        "animation_pick_filter": filt,
        "animation_pick_label": pick_label,
        "animation_counts": counts,
        # Convenience for Overview one-liner
        "summary": f"{tts_label} · {pick_label}",
    }
