"""Read-only chat vs announcement voice matrix (Voice Unification Phase 1).

Honest snapshot for the Voice tab: active persona's announce voice id vs the
current announcement TTS engine selection and master gate. Conversation
realtime voice is a separate stack — we surface that clearly, never claim
parity until Phase 3 criteria are met.
"""

from __future__ import annotations

from typing import Any


def build_voice_matrix() -> dict[str, Any]:
    """Build a small JSON-friendly matrix. Never raises."""
    persona_name = None
    persona_id = None
    persona_voice = None
    try:
        from ..identity.personas import current_persona
        p = current_persona()
        if p is not None:
            persona_name = p.name
            persona_id = p.id
            persona_voice = p.voice
    except Exception:
        pass

    announce_engine = None
    announce_voice = None
    voice_source = None
    network_cfg = False
    announce_engines_available: list[str] = []
    try:
        from . import engines as tts
        sel = tts.current_selection()
        announce_engine = sel.get("engine_id")
        announce_voice = sel.get("voice") or None
        voice_source = sel.get("voice_source")
        network_cfg = bool(sel.get("network_configured"))
        announce_engines_available = [
            e["id"] for e in (sel.get("available_engines") or []) if e.get("available")
        ]
    except Exception:
        pass

    tts_gate_on = False
    try:
        from .gate import enabled as tts_enabled
        tts_gate_on = bool(tts_enabled())
    except Exception:
        tts_gate_on = False

    # Persona.voice is a piper-style id. Network engines use a different
    # namespace (alloy, …). Matching only makes sense for on-device piper ids.
    same_id = (
        bool(persona_voice)
        and bool(announce_voice)
        and str(persona_voice) == str(announce_voice)
        and announce_engine == "piper"
    )
    if not tts_gate_on:
        parity = "gate_off"
        parity_label = (
            "announce TTS gate OFF — stacks not compared for live speech"
        )
    elif announce_engine == "network":
        parity = "namespace_mismatch"
        parity_label = (
            "network announce voice id ≠ persona piper id "
            "(and both differ from chat realtime)"
        )
    elif same_id:
        parity = "announce_ids_match"
        parity_label = (
            "persona voice id matches selected announce voice "
            "(engine still separate from chat realtime)"
        )
    else:
        parity = "mismatch_or_unknown"
        parity_label = (
            "persona announce voice and selected TTS voice differ (or unknown)"
        )

    return {
        "persona": {
            "id": persona_id,
            "name": persona_name,
            "announce_voice_id": persona_voice,
            "note": (
                "Persona.voice is a piper-style id used for greets / announce "
                "when engine is piper; not the conversation realtime voice."
            ),
        },
        "announcement_tts": {
            "gate_enabled": tts_gate_on,
            "engine_id": announce_engine,
            "voice": announce_voice,
            "voice_source": voice_source,
            "network_configured": network_cfg,
            "available_engines": announce_engines_available,
        },
        "conversation": {
            "stack": "realtime_session",
            "note": (
                "Conversation-agent voice is owned by the chat backend; "
                "not controlled by this Voice tab."
            ),
        },
        "honesty": {
            "persona_voice_namespace": "piper_id",
            "network_voice_namespace": "provider_id",
            "note": (
                "Prefer network when URL+key set (soft). Persona ids are never "
                "sent as network voice parameters. Gate stays default OFF."
            ),
        },
        "parity": parity,
        "parity_label": parity_label,
        "phase": "2-persona-switch-voice-defaults",
    }
