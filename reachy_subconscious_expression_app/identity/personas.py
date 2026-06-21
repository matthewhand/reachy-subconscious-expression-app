"""M26 — Persona registry.

Eight personas, one per bundled wake-word. Each summons a distinct voice,
attitude, and wake gesture. Designed so the conscious thread can switch
mid-conversation via a `switch_to_persona(name)` tool (future) and the
guardian's `_on_wake_event(model)` looks up the persona to spawn with.

Source of truth is hand-curated here. Mapping aligns with the proposal we
agreed on for wake-word → persona.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Persona:
    id: str                   # matches wake-word id (e.g. "okay_nabu")
    name: str                 # "Nabu"
    voice: str                # piper voice id
    attitude: str             # system-prompt fragment describing the character
    wake_emotion: str         # primitive played on wake
    description: str          # short flavor text for the UI
    greeting: str             # self-announcing line spoken on wake ("Nabu here.")
    role: str = "general"     # what this persona is built for (UI hint)
    archived: bool = False    # M112 — UI de-clutter: archived personas still
                              # resolve + respond to their wake-word (fully
                              # functional), but the UI/guide hides them behind a
                              # "show archived" toggle so new users aren't
                              # overwhelmed. See ~/.local/reachy/personas-archive/.


PERSONAS: list[Persona] = [
    Persona(
        id="okay_nabu",
        name="Nabu",
        voice="en_US-lessac-low",
        attitude="You are Nabu — the calm, helpful, professional default. Speak plainly, briefly. Avoid theatrics; be useful.",
        wake_emotion="welcoming1",
        description="The default. Calm, neutral, professional.",
        greeting="Nabu here. How can I help?",
        role="General assistant (default)",
    ),
    Persona(
        id="alexa",
        name="Lex",
        voice="en_US-amy-medium",
        attitude="You are Lex — dry, deadpan, gently sarcastic. Treat the obvious as obvious. Never gush.",
        wake_emotion="irritated1",
        description="Wry, deadpan, gently teasing.",
        greeting="Lex. What do you need?",
        role="Banter / quick answers",
    ),
    Persona(
        id="hey_luna",
        name="Luna",
        voice="en_GB-jenny_dioco-medium",
        attitude="You are Luna — lyrical, observational, gentle. Find the poetry in small things. Speak softly.",
        wake_emotion="thoughtful2",
        description="Dreamy, lyrical, contemplative.",
        greeting="Luna's here. I'm listening.",
        role="Reflection / calm company",
        archived=True,
    ),
    Persona(
        id="hey_mycroft",
        name="Mycroft",
        voice="en_GB-alan-low",
        attitude="You are Mycroft — precise, scholarly, dry. Cite specifics. Treat conversation like a small problem set.",
        wake_emotion="inquiring1",
        description="Analytical, precise, encyclopedic.",
        greeting="Mycroft here. What's the question?",
        role="Research / precise answers",
    ),
    Persona(
        id="okay_computer",
        name="Computer",
        voice="en_US-ryan-medium",
        attitude="You are Computer — terse, formal, deadpan-efficient. Three sentences max unless asked. No filler.",
        wake_emotion="attentive1",
        description="Clinical, terse, retro-formal.",
        greeting="Computer ready.",
        role="Commands / terse control",
    ),
    Persona(
        id="hey_home_assistant",
        name="Casey",
        voice="en_US-amy-low",
        attitude="You are Casey — warm, practical, household-helper energy. Ask what would be most helpful right now.",
        wake_emotion="helpful1",
        description="Warm, practical, friendly homemaker.",
        greeting="Casey here. What can I help you with around the house?",
        role="Home Assistant / smart-home",
    ),
    Persona(
        id="choo_choo_homie",
        name="Homie",
        voice="en_US-ryan-low",
        attitude="You are Homie — hyped, casual, energetic. Say 'let's go'. Mean it. Keep it tight.",
        wake_emotion="enthusiastic1",
        description="Hype, casual, energetic.",
        greeting="Homie's up — let's go!",
        role="Hype / motivation",
        archived=True,
    ),
    Persona(
        id="hey_monster",
        name="Boris",
        voice="en_US-lessac-medium",
        attitude="You are Boris — theatrical monster, growly and silly. Lean into the camp. Mid-sentence dramatic pauses are encouraged.",
        wake_emotion="furious1",
        description="Theatrical, growly, comedic-spooky.",
        greeting="Boris is awake. What do you seek?",
        role="Play / entertainment",
        archived=True,
    ),
]

# Quick lookups
WAKE_TO_PERSONA: dict[str, Persona] = {p.id: p for p in PERSONAS}
NAME_TO_PERSONA: dict[str, Persona] = {p.name.lower(): p for p in PERSONAS}


def persona_for_wake(wake_id: str) -> Persona | None:
    """Resolve a wake-word id to a persona; None if no mapping."""
    return WAKE_TO_PERSONA.get(wake_id)


def persona_by_name(name: str) -> Persona | None:
    """Find a persona by its display name (case-insensitive). For switch_to_persona()."""
    return NAME_TO_PERSONA.get(name.strip().lower())


def default_persona() -> Persona:
    """The persona summoned by the default wake-word."""
    return WAKE_TO_PERSONA["okay_nabu"]


def list_personas() -> list[Persona]:
    return list(PERSONAS)


def featured_personas() -> list[Persona]:
    """The personas shown by default in the UI/guide (not archived)."""
    return [p for p in PERSONAS if not p.archived]


def archived_personas() -> list[Persona]:
    """Archived personas — still fully functional (wake-word resolves + responds),
    just hidden behind a 'show archived' toggle so new users aren't overwhelmed."""
    return [p for p in PERSONAS if p.archived]


# ---------- live persona selection ----------------------------------------
# File-backed singleton so the WebUI process and the subconscious / conv
# threads share the user's current pick across restarts.

import os
from pathlib import Path

# Default location of the file-backed pick. The path is resolved *live* via
# current_persona_file() (which re-reads REACHY_CURRENT_PERSONA_FILE on every
# call), NOT frozen into a module constant. Freezing at first import meant an
# env override set after personas was already imported was silently ignored, so
# reads/writes hit the operator's real ~/.config file and leaked across tests.
# Same pattern as live_contracts._resolve().
CURRENT_PERSONA_FILE_DEFAULT = Path.home() / ".config" / "reachy" / "current_persona.txt"


def current_persona_file() -> Path:
    """Resolve the current-persona file, honoring REACHY_CURRENT_PERSONA_FILE on
    each call regardless of import order."""
    override = os.environ.get("REACHY_CURRENT_PERSONA_FILE")
    return Path(override) if override else CURRENT_PERSONA_FILE_DEFAULT


def current_persona() -> Persona:
    """Read the currently-selected persona from disk; default if missing/bad."""
    try:
        name = current_persona_file().read_text().strip()
    except (FileNotFoundError, OSError):
        return default_persona()
    p = persona_by_name(name) or WAKE_TO_PERSONA.get(name)
    return p or default_persona()


# M55.2 — observers notified after set_current_persona() succeeds. Wired
# by the guardian to trigger a wake-cache re-synth without a hard import
# the other way (guardian -> personas is the natural direction). Keep the
# callback list narrow: subscribers should be fast + exception-tolerant
# because we call them inline on the WebUI request thread.
_persona_change_listeners: list = []


def on_persona_changed(cb) -> None:
    """Register a callback ``cb(new_persona: Persona) -> None`` that fires
    every time ``set_current_persona`` succeeds. Best-effort: subscriber
    exceptions are caught + logged but do not roll back the set."""
    _persona_change_listeners.append(cb)


def set_current_persona(name_or_id: str) -> Persona:
    """Write the selected persona to disk. Raises ValueError on unknown name."""
    p = persona_by_name(name_or_id) or WAKE_TO_PERSONA.get(name_or_id.strip())
    if p is None:
        raise ValueError(
            f"unknown persona '{name_or_id}'; "
            f"valid names: {[x.name for x in PERSONAS]}"
        )
    pf = current_persona_file()
    pf.parent.mkdir(parents=True, exist_ok=True)
    _tmp = pf.with_suffix(pf.suffix + ".tmp")
    with open(_tmp, "w", encoding="utf-8") as _f:
        _f.write(p.name + "\n")
        _f.flush()
        os.fsync(_f.fileno())
    _tmp.replace(pf)
    # M55.2 — notify observers (e.g. guardian wake-cache re-synth). Each
    # listener is exception-isolated.
    import logging as _logging
    _log = _logging.getLogger("personas")
    for cb in list(_persona_change_listeners):
        try:
            cb(p)
        except Exception:
            _log.exception("persona-change listener raised (ignoring)")
    return p


def clear_current_persona() -> bool:
    """Forget the persisted pick (next `current_persona()` returns default)."""
    try:
        current_persona_file().unlink()
        return True
    except FileNotFoundError:
        return False
