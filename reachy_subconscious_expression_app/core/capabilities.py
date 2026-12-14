"""M74 — spoken capability announcement + the 'help' action-wakeword binding.

Turns the armed wake-word set into a natural-language announcement the robot
can speak — on boot (full enumeration) and on demand via the *help* word.

This is the first concrete step toward M64 (wakeword → mode routing): it
introduces a single **action wake-word** (the help word) that triggers an
 ANNOUNCE action instead of the usual persona-switch + conversation. Today
there is exactly one non-chat action (help/announce); M64 generalises this to
a file-backed, WebUI-editable wakeword→mode table.

Help-word binding: we have no dedicated ``reachy_help`` / ``hey_reachy``
microWakeWord ONNX yet, so the help action is temporarily bound to the
existing ``okay_computer`` model (the closest shipped word to the user's
"hey computer"). Swapping to a real model later is a one-line change here —
no call-site touches. While bound this way, ``okay_computer`` no longer
voice-wakes the "Computer" persona (still reachable via the WebUI / the
simulate-wake control).
"""

from __future__ import annotations

# Temporary help-word binding — see module docstring. Change this one constant
# (and re-arm the model) once a dedicated 'reachy help' ONNX is trained.
HELP_WAKE_MODEL = "okay_computer"

# M86 (Guard mode) — action wake-word that TOGGLES the watchful guard patrol
# instead of summoning a persona / starting a conversation. Like the help word
# this is an ACTION binding (see _handle_guard_wake in the orchestrator), not a
# persona, so it is deliberately excluded from the spoken capability list below.
# Temporarily bound to the existing ``alexa`` model (the closest shipped word);
# swapping to a dedicated 'guard mode' ONNX later is a one-line change here.
# Issue #15: configurable via REACHY_GUARD_WAKE_MODEL env var (default "alexa").
# Set to empty string/unset to disable the guard toggle wake entirely;
# guard can still be toggled via POST /guard/enter and /guard/exit.
import os as _os
_raw_guard = _os.environ.get("REACHY_GUARD_WAKE_MODEL", "alexa").strip()
GUARD_WAKE_MODEL: str = "" if _raw_guard.lower() in ("none", "off", "disabled", "false", "0", "") else _raw_guard
del _os

# The listener's stop-word (M8). Spoken in the announcement so users know how
# to end a conversation.
STOP_WORD = "stop"


# Display string for a wake-word routed to the (pending-M65) ha_assist mode.
# The mode IS selectable + persisted today; until M65 lands the guardian stub
# falls back to expressive_chat with a WARN — say so in the table.
HA_ASSIST_MODE_LABEL = "ha_assist (falls back — M65 pending)"


def wake_mode_for(wake_id: str) -> str:
    """The display MODE of a wake-word (what saying it does).

    M64 — re-pointed (as documented since M67) from the old static
    derivation to the file-backed, WebUI-editable ``wakewords.mode_map``.
    The UI and routes read modes only through this function; the
    ORCHESTRATOR's actual dispatch reads ``mode_map.mode_for`` directly
    (this is presentation, that is routing).

    Derivation, mirroring the orchestrator's dispatch order (action words
    resolve BEFORE the mode map and are never in it):
      * the help word   -> "help / announce (action)"
      * the guard word  -> "guard toggle (action)"
      * the stop word   -> "stop word"
      * mode ha_assist  -> ``HA_ASSIST_MODE_LABEL`` (stub falls back, M65)
      * mode idle       -> "idle (no conversation)"
      * mode expressive_chat + persona -> "chat — <Persona>"
      * anything else   -> "unassigned"
    """
    if wake_id == HELP_WAKE_MODEL:
        return "help / announce (action)"
    if GUARD_WAKE_MODEL and wake_id == GUARD_WAKE_MODEL:
        return "guard toggle (action)"
    if wake_id == STOP_WORD:
        return "stop word"
    from ..wakewords import mode_map  # lazy: mode_map lazily imports us back
    mode = mode_map.mode_for(wake_id)
    if mode == mode_map.MODE_HA_ASSIST:
        return HA_ASSIST_MODE_LABEL
    if mode == getattr(mode_map, "MODE_IDLE", "idle"):
        return "idle (no conversation)"
    from ..identity import personas

    try:
        p = personas.persona_for_wake(wake_id)
    except Exception:
        p = None
    if p is not None:
        return f"chat — {p.name}"
    return "unassigned"


def humanize_wake_id(wake_id: str) -> str:
    """``"okay_nabu"`` -> ``"okay nabu"`` so TTS reads it as words, not an id."""
    return wake_id.replace("_", " ").strip()


def _spoken_role(role: str) -> str:
    """Make a persona ``role`` (a UI hint) read cleanly as speech.

    Drops any parenthetical, turns ``/`` into "or", ``-`` into a space, and
    lower-cases. ``"Home Assistant / smart-home"`` -> ``"home assistant or
    smart home"``; ``"General assistant (default)"`` -> ``"general assistant"``.
    """
    r = role.split("(")[0]
    r = r.replace("/", " or ").replace("-", " ")
    return " ".join(r.split()).lower()


def build_capability_announcement(
    armed_models: list[str],
    *,
    help_model: str = HELP_WAKE_MODEL,
    guard_model: str = GUARD_WAKE_MODEL,
    stop_word: str = STOP_WORD,
) -> str:
    """Build the spoken "here's what you can say" announcement.

    Enumerates each armed wake-word that maps to a persona (skipping the help
    word and the guard word, which are actions not personas), then tells the
    user about the help word and the stop word. Words are humanised for TTS.
    Returns a single space-joined string; never raises (a missing persona
    mapping is skipped).
    """
    parts: list[str] = ["Reachy online."]
    from ..identity import personas

    persona_lines: list[str] = []
    for wid in armed_models:
        if wid in (help_model, guard_model):
            continue  # action words (help/guard) are announced separately, not personas
        p = personas.persona_for_wake(wid)
        if p is None:
            continue
        persona_lines.append(
            f"Say {humanize_wake_id(wid)} to wake {p.name}, "
            f"{_spoken_role(p.role)}."
        )

    if persona_lines:
        parts.append("Here is what you can say.")
        parts.extend(persona_lines)

    parts.append(f"Say {stop_word} to end a conversation.")

    # End on the help word so the last thing the user hears is how to replay
    # this whole list — that's the moment they're most likely to want it.
    if help_model in armed_models:
        parts.append(
            f"And say {humanize_wake_id(help_model)} any time to hear this "
            f"list again."
        )

    return " ".join(parts)
