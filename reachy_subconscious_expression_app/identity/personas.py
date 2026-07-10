"""M26 — Persona registry.

The built-in list is a **starter / example** set. If no user personas config
is found (personas.json), we load the starter and write a copy of it to the
user config location so the operator can treat it as an editable starter
loader config.

User config (if present) completely replaces the starter list.
Supports the same dataclass fields. One persona per wake-word id.

See also: current_persona.txt for the active selection.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("personas")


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


# The package-shipped list is the STARTER / EXAMPLE only.
# Loaded when no user config file is present; we then write a copy of the
# starter to the user location so it acts as "starter loader config if none found".
STARTER_PERSONAS: list[Persona] = [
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


def personas_config_file() -> Path:
    """User-editable personas list (JSON). Takes precedence over starter.

    Resolution (live, like current_persona_file):
      1. REACHY_PERSONAS_FILE (full path)
      2. ~/reachy-boot/personas.json   (if ~/reachy-boot exists — common layout)
      3. ~/.config/reachy/personas.json
    If the file does not exist we fall back to STARTER_PERSONAS and write a
    copy of the starter so the user has an editable "starter loader config".
    """
    override = os.environ.get("REACHY_PERSONAS_FILE")
    if override:
        return Path(override)
    boot_dir = Path.home() / "reachy-boot"
    if boot_dir.exists():
        return boot_dir / "personas.json"
    return Path.home() / ".config" / "reachy" / "personas.json"


def _write_starter_personas_config() -> Path | None:
    """Write the starter list as a user-editable JSON starter config.
    Idempotent / safe: only writes if target does not exist."""
    target = personas_config_file()
    if target.exists():
        return None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "note": "Starter / example personas config. Edit or replace to customize the list of personas (and their wake ids, voices, attitudes, etc). If this file exists it replaces the built-in starter.",
            "personas": [
                {
                    "id": p.id,
                    "name": p.name,
                    "voice": p.voice,
                    "attitude": p.attitude,
                    "wake_emotion": p.wake_emotion,
                    "description": p.description,
                    "greeting": p.greeting,
                    "role": p.role,
                    "archived": p.archived,
                }
                for p in STARTER_PERSONAS
            ],
        }
        _tmp = target.with_suffix(target.suffix + ".tmp")
        with open(_tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        _tmp.replace(target)
        log.info("Wrote starter personas config to %s", target)
        return target
    except Exception:
        log.exception("Failed to write starter personas config to %s", target)
        return None


def _load_personas() -> list[Persona]:
    """Return the effective personas list.

    User config file (if present and readable) wins completely.
    Otherwise use STARTER_PERSONAS (and ensure a copy was written for the user).
    """
    cfg = personas_config_file()
    if cfg.exists():
        try:
            raw = json.loads(cfg.read_text(encoding="utf-8"))
            items = raw.get("personas", raw) if isinstance(raw, dict) else raw
            out: list[Persona] = []
            for d in items or []:
                if not isinstance(d, dict):
                    continue
                pid = d.get("id") or d.get("name", "").lower().replace(" ", "_")
                if not pid:
                    continue
                out.append(
                    Persona(
                        id=str(pid),
                        name=str(d.get("name", pid)),
                        voice=str(d.get("voice", "en_US-lessac-low")),
                        attitude=str(d.get("attitude", "")),
                        wake_emotion=str(d.get("wake_emotion", "welcoming1")),
                        description=str(d.get("description", "")),
                        greeting=str(d.get("greeting", f"{d.get('name', pid)} here.")),
                        role=str(d.get("role", "general")),
                        archived=bool(d.get("archived", False)),
                    )
                )
            if out:
                return out
            log.warning("personas config %s was empty/invalid; falling back to starter", cfg)
        except Exception:
            log.exception("Failed to load user personas config %s; using starter", cfg)

    # No (valid) user config — use starter and write one for editing if possible
    _write_starter_personas_config()
    return list(STARTER_PERSONAS)

# Effective list (computed from user config or starter bootstrap)
PERSONAS: list[Persona] = _load_personas()

# Quick lookups (rebuilt from effective list)
WAKE_TO_PERSONA: dict[str, Persona] = {p.id: p for p in PERSONAS}
NAME_TO_PERSONA: dict[str, Persona] = {p.name.lower(): p for p in PERSONAS}


def persona_for_wake(wake_id: str) -> Persona | None:
    """Resolve a wake-word id to a persona; None if no mapping."""
    return WAKE_TO_PERSONA.get(wake_id)


def persona_by_name(name: str) -> Persona | None:
    """Find a persona by its display name (case-insensitive).

    Lookup helper for handoff / future mid-conversation switch; there is no
    ``switch_to_persona`` tool yet (skills mention it as aspirational).
    """
    return NAME_TO_PERSONA.get(name.strip().lower())


def default_persona() -> Persona:
    """The persona summoned by the default wake-word."""
    return WAKE_TO_PERSONA.get("okay_nabu") or (PERSONAS[0] if PERSONAS else None)  # type: ignore


def list_personas() -> list[Persona]:
    """All personas (from user config if present, else the bootstrapped starter)."""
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
    import logging as _logging
    _log = _logging.getLogger("personas")
    # Phase 2A — align announcement TTS voice file with this persona's piper
    # id so resolve_announce_voice stays honest across WebUI/guardian
    # processes after a switch. Never touches the TTS master gate or engine
    # selection (network soft-prefer must remain operator-controlled).
    try:
        from ..tts.engines import set_voice_selection
        if p.voice:
            set_voice_selection(p.voice)
    except Exception:
        _log.debug(
            "set_current_persona: announce voice file sync failed (non-fatal)",
            exc_info=True,
        )
    # M55.2 — notify observers (e.g. guardian wake-cache re-synth). Each
    # listener is exception-isolated.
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
