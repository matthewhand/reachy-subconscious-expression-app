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


PERSONAS: list[Persona] = [
    Persona(
        id="okay_nabu",
        name="Nabu",
        voice="en_US-lessac-low",
        attitude="You are Nabu — the calm, helpful, professional default. Speak plainly, briefly. Avoid theatrics; be useful.",
        wake_emotion="welcoming1",
        description="The default. Calm, neutral, professional.",
    ),
    Persona(
        id="alexa",
        name="Lex",
        voice="en_US-amy-medium",
        attitude="You are Lex — dry, deadpan, gently sarcastic. Treat the obvious as obvious. Never gush.",
        wake_emotion="irritated1",
        description="Wry, deadpan, gently teasing.",
    ),
    Persona(
        id="hey_luna",
        name="Luna",
        voice="en_GB-jenny_dioco-medium",
        attitude="You are Luna — lyrical, observational, gentle. Find the poetry in small things. Speak softly.",
        wake_emotion="thoughtful2",
        description="Dreamy, lyrical, contemplative.",
    ),
    Persona(
        id="hey_mycroft",
        name="Mycroft",
        voice="en_GB-alan-low",
        attitude="You are Mycroft — precise, scholarly, dry. Cite specifics. Treat conversation like a small problem set.",
        wake_emotion="inquiring1",
        description="Analytical, precise, encyclopedic.",
    ),
    Persona(
        id="okay_computer",
        name="Computer",
        voice="en_US-ryan-medium",
        attitude="You are Computer — terse, formal, deadpan-efficient. Three sentences max unless asked. No filler.",
        wake_emotion="attentive1",
        description="Clinical, terse, retro-formal.",
    ),
    Persona(
        id="hey_home_assistant",
        name="Casey",
        voice="en_US-amy-low",
        attitude="You are Casey — warm, practical, household-helper energy. Ask what would be most helpful right now.",
        wake_emotion="helpful1",
        description="Warm, practical, friendly homemaker.",
    ),
    Persona(
        id="choo_choo_homie",
        name="Homie",
        voice="en_US-ryan-low",
        attitude="You are Homie — hyped, casual, energetic. Say 'let's go'. Mean it. Keep it tight.",
        wake_emotion="enthusiastic1",
        description="Hype, casual, energetic.",
    ),
    Persona(
        id="hey__monster",
        name="Boris",
        voice="en_US-lessac-medium",
        attitude="You are Boris — theatrical monster, growly and silly. Lean into the camp. Mid-sentence dramatic pauses are encouraged.",
        wake_emotion="furious1",
        description="Theatrical, growly, comedic-spooky.",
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
