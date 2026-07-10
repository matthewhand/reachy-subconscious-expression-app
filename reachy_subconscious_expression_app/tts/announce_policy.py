"""Phase 2 announcement voice *policy* — who speaks when.

Three cases (production contracts):

1. **Persona greet / self-announce** (wake word, active persona switch greet)
   → ``current_persona().voice`` (piper id), set by the guardian greet path
   and/or ``resolve_announce_voice`` after ``set_current_persona``.

2. **Loud notifications** (high/critical content desires without sender voice)
   → ``announce_voice=None`` on the desire; ``resolve_announce_voice`` maps to
   the current persona (via live persona + ``tts-voice.txt`` sync). Gated by
   the master TTS gate (default OFF).

3. **System capability lines** (boot spiel, help wake-word, guard enter/exit)
   → **always the default persona** (starter "Nabu"/``okay_nabu``), *not* the
   currently selected character. These are Reachy-as-system listing what it
   can do, not a character self-intro.

This module is the single place policy is named so docs and tests cannot
drift from the guardian enqueue paths.
"""

from __future__ import annotations

from typing import Optional


def system_capability_announce_voice() -> Optional[str]:
    """Piper voice id for boot / help / guard mode system lines.

    Always ``default_persona().voice`` — independent of the active character.
    Returns ``None`` only if personas are unavailable (caller degrades).
    """
    try:
        from ..identity.personas import default_persona
        p = default_persona()
        if p is not None and getattr(p, "voice", None):
            return str(p.voice)
    except Exception:
        return None
    return None


def system_capability_wake_gesture() -> Optional[str]:
    """Wake emotion primitive for system capability announces (default persona)."""
    try:
        from ..identity.personas import default_persona
        p = default_persona()
        if p is not None and getattr(p, "wake_emotion", None):
            return str(p.wake_emotion)
    except Exception:
        return None
    return None
