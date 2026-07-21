"""Operator-facing dual-audio status for Live chrome / Overview / Express.

Three independent sound layers confuse operators when invisible:

1. **Conversation realtime** — chat backend voice (not this TTS stack).
2. **Announcement TTS** — subconscious speak / notify; master gate, default OFF.
3. **Animation sidecars** — per-primitive SFX + ambient pick filter
   (all / silent / sound).

This module builds a small JSON payload for ``/state``, ``/ws/state`` header
chips, and any other consumer. Pure functions — unit-testable without HTTP.

Labels use **announce:** / **sfx:** wording so chips are not read as the
conversation voice.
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
    sfx_master_on = True
    speakers_muted = False  # mute-all vol 0% latch (not mere master-off default)
    pre_silent_volume = None
    try:
        from ..expression import animation_audio as aa
        pick_filter = aa.pick_filter()
        try:
            sfx_master_on = bool(aa.sound_enabled())
        except Exception:
            sfx_master_on = True
        try:
            pre_silent_volume = aa.pre_silent_volume()
            speakers_muted = (not sfx_master_on) and (pre_silent_volume is not None)
        except Exception:
            speakers_muted = False
            pre_silent_volume = None
        # Never call aa.catalog() here — it builds full entry lists and used to
        # hit SDK move.get() per emotion, pegging the webui event loop so
        # /state and /ws/state stop answering. counts_summary is disk-cached.
        try:
            counts = dict(aa.counts_summary() or counts)
        except Exception:
            pass
    except Exception:
        pass

    # Chip labels — distinct from conversation "voice" chip (engine id).
    tts_label = "announce: on" if announce_on else "announce: off"
    filt = str(pick_filter or "all")
    if speakers_muted:
        pick_label = "sfx: mute all (vol 0%)"
        anim_state = "mute_all"
    elif not sfx_master_on:
        pick_label = "sfx: off"
        anim_state = "off"
    elif filt == "silent":
        pick_label = "sfx: silent"
        anim_state = filt
    elif filt == "sound":
        pick_label = "sfx: sound"
        anim_state = filt
    else:
        pick_label = "sfx: all"
        anim_state = filt

    layers = {
        "conversation": {
            "id": "conversation",
            "title": "Chat voice",
            "state": "realtime",
            "label": "chat · realtime",
            "note": "Conversation-agent session voice — not announcement TTS.",
            "href": None,
        },
        "announce": {
            "id": "announce",
            "title": "Announcement TTS",
            "state": "on" if announce_on else "off",
            "label": tts_label,
            "note": (
                "Notifications, greets, motion announce_text. "
                "Master gate default OFF (WIP)."
            ),
            "href": "/voice",
        },
        "animation": {
            "id": "animation",
            "title": "Animation SFX",
            "state": anim_state,
            "label": pick_label,
            "note": (
                "Motion sidecar .ogg/.wav. Master off = no sidecars; "
                "Mute all also latches speaker vol 0% (speakers_muted)."
            ),
            "href": "/animation_audio",
            "counts": counts,
            "enabled": sfx_master_on,
            "speakers_muted": speakers_muted,
        },
    }

    return {
        "announce_tts_enabled": announce_on,
        "announce_tts_label": tts_label,
        "animation_sound_enabled": sfx_master_on,
        "animation_pick_filter": filt,
        "animation_pick_label": pick_label,
        "animation_counts": counts,
        "speakers_muted": speakers_muted,
        "pre_silent_volume": pre_silent_volume,
        "layers": layers,
        # Convenience for Overview one-liner
        "summary": f"{tts_label} · {pick_label}",
    }
