"""M64 — file-backed wakeword → MODE routing map.

Second mapping axis for wake-words. M26 gave every wake model a PERSONA
(``personas.WAKE_TO_PERSONA``); all of them launched the one expressive-chat
conscious. This module adds the MODE axis — what kind of session a wake-word
starts:

  * ``expressive_chat`` — the current realtime-LLM conversation path
    (byte-identical to pre-M64 behaviour).
  * ``ha_assist``       — the Home-Assistant assist pipeline (M65, NOT built
    yet; the guardian's dispatch stub WARNs + falls back to expressive_chat
    so the wake is never swallowed).
  * ``idle``            — energise / animate / listen, do NOT start
    conversation or the HF dialog. Antenna-noise is left untouched.

ACTION wake-words are deliberately NOT in this map. The help word
(``capabilities.HELP_WAKE_MODEL`` → announce) and the guard word
(``capabilities.GUARD_WAKE_MODEL`` → guard toggle) are a THIRD kind of
mapping that the guardian dispatches on BEFORE persona/mode resolution ever
runs (see ``Guardian._on_wake_event``). A mode entry for an action word
could therefore never take effect: writes refuse them (route 400s) and
hand-edited entries are dropped with a WARN. The stop word likewise.

Storage: ``~/.local/state/reachy/wake-modes.json`` (XDG persistent state,
``state_paths.persistent_path``; env-overridable ``REACHY_WAKE_MODE_FILE``
for tests/ops — armed_set.py conventions). Operator config that must
survive a reboot. The path resolves at CALL time so per-test env
redirection always wins regardless of import order.

File shape (hand-editable, flat — the document IS the map):

    {"okay_nabu": "expressive_chat", "hey_home_assistant": "ha_assist"}

Precedence per model: file entry > ``DEFAULT_MODE_MAP`` > expressive_chat.
Defaults: every model → expressive_chat, EXCEPT ``hey_home_assistant``
(verified present in the bundled model set) → ``ha_assist`` — the natural
home for the M65 HA-assist pipeline (its persona Casey is the smart-home
character).

Unlike the armed-set there is NO guardian poll / re-arm: the map is
consulted per wake EVENT inside ``_on_wake_event``, so a file edit applies
on the very next wake with no listener restart (hence no
``file_signature()`` here).

Writes are atomic (tmp + ``os.replace``) and hand-edited files are read
FORGIVINGLY: non-dict JSON, unknown models, unknown modes, action words and
the stop word are dropped with a WARN — a typo can never break wake routing
(the model just routes by default).
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from ..core.state_paths import persistent_path as _persistent_path
from . import registry as wakeword_registry
from .registry import STOP_WORD_NAME

log = logging.getLogger("wake-mode-map")

ENV_FILE = "REACHY_WAKE_MODE_FILE"
BASENAME = "wake-modes.json"

MODE_EXPRESSIVE_CHAT = "expressive_chat"
MODE_HA_ASSIST = "ha_assist"
MODE_IDLE = "idle"
# Ordered for UI dropdowns; membership checks use this too.
MODES: tuple[str, ...] = (MODE_EXPRESSIVE_CHAT, MODE_HA_ASSIST, MODE_IDLE)

# Close variants the detector / UI / logs may use for the chat wake-word.
_NABU_ALIASES = frozenset({"okay_nabu", "ok_nabu", "okaynabu", "oknabu"})


def normalize_wake_model(model: str) -> str:
    """Case-insensitive model id; map ok/okay nabu variants to okay_nabu."""
    key = str(model).strip().lower().replace("-", "_")
    key = "_".join(key.split())
    if key in _NABU_ALIASES:
        return "okay_nabu"
    return key


def known_wake_model_names() -> set[str]:
    """Catalog for /simulate/wake: disk models plus shipped ids/aliases.

    ``list_models()`` can be empty in a checkout without the ``.tflite``
    weights; ``okay_nabu`` and the persona wake ids still count.
    """
    names = {wakeword_registry.DEFAULT_WAKE}
    names.update(_NABU_ALIASES)
    names.update(DEFAULT_MODE_MAP)
    try:
        names.update(wakeword_registry.list_models())
    except Exception:
        log.debug("list_models failed while building wake catalog", exc_info=True)
    try:
        from ..identity.personas import WAKE_TO_PERSONA
        names.update(WAKE_TO_PERSONA)
    except Exception:
        log.debug("persona catalog unavailable for wake names", exc_info=True)
    return {normalize_wake_model(n) for n in names if n}


def is_known_wake_model(model: str) -> bool:
    """True for a real wake-word id (after nabu-alias normalisation)."""
    key = normalize_wake_model(model)
    return bool(key) and key in known_wake_model_names()

# Built-in defaults (file entries override). Anything absent here routes to
# expressive_chat. ``hey_home_assistant`` ships pointing at the (pending)
# M65 ha_assist mode — until M65 lands the guardian stub falls back to
# expressive_chat with a WARN, so behaviour is unchanged minus the log line.
DEFAULT_MODE_MAP: dict[str, str] = {
    "hey_home_assistant": MODE_HA_ASSIST,
}


def mode_file() -> Path:
    """Resolve the store path at call time (env override > XDG state dir)."""
    return _persistent_path(ENV_FILE, BASENAME)


def _action_words() -> set[str]:
    """The action wake-word bindings (help/announce + guard toggle).

    Imported lazily: ``capabilities`` imports this module inside
    ``wake_mode_for`` (the M64 display seam), so a top-level import here
    would be circular.
    """
    try:
        from ..core import capabilities
        return {w for w in (capabilities.HELP_WAKE_MODEL, capabilities.GUARD_WAKE_MODEL) if w}
    except Exception:  # pragma: no cover - defensive, capabilities is local
        log.exception("could not resolve action wake-words")
        return set()


def _available_names(available: dict | None = None) -> set[str]:
    """Names of actually-present model files (the validation universe)."""
    if available is None:
        try:
            available = wakeword_registry.list_models()
        except Exception:
            log.exception("could not list wake models for validation")
            return set()
    return set(available.keys())


def read() -> dict | None:
    """Raw parsed store file, or None when absent/corrupt (non-fatal)."""
    p = mode_file()
    try:
        if p.exists():
            d = json.loads(p.read_text())
            if isinstance(d, dict):
                return d
            log.warning("%s is not a JSON object — ignoring", p)
    except Exception:
        log.warning("%s unreadable — ignoring", p, exc_info=True)
    return None


def _write(d: dict) -> None:
    """Atomic write (tmp + replace) so readers never see a torn file."""
    p = mode_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as _f:
        _f.write(json.dumps(d, indent=2))
        _f.flush()
        os.fsync(_f.fileno())
    os.replace(tmp, p)


def mode_overrides(available: dict | None = None) -> dict[str, str]:
    """The validated file-backed {model: mode} map ({} when no usable file).

    Forgiving read: entries with an unknown mode, an unknown model, an
    action word or the stop word are dropped with a WARN; the rest survive.
    Never raises.
    """
    d = read()
    if d is None:
        return {}
    known = _available_names(available)
    actions = _action_words()
    valid: dict[str, str] = {}
    for model, mode in d.items():
        model = str(model).strip()
        mode = str(mode).strip()
        if mode not in MODES:
            log.warning("mode-map file: %r has unknown mode %r — dropping "
                        "(valid: %s)", model, mode, list(MODES))
            continue
        if model in actions:
            log.warning("mode-map file: %r is an ACTION wake-word (help/"
                        "guard) — dropping; action words dispatch before "
                        "mode resolution and cannot be re-pointed here", model)
            continue
        if model == STOP_WORD_NAME:
            log.warning("mode-map file: %r is the stop-word, not a wake "
                        "model — dropping", model)
            continue
        if known and model not in known:
            log.warning("mode-map file: unknown model %r — dropping "
                        "(have %s)", model, sorted(known))
            continue
        valid[model] = mode
    return valid


def mode_for(model: str, available: dict | None = None) -> str:
    """The routed MODE for a wake model: file > defaults > expressive_chat.

    Never raises — the guardian calls this inside the live wake path, so any
    surprise degrades to the historical expressive_chat behaviour.
    Model ids are matched case-insensitively; ``ok nabu`` / ``ok_nabu``
    resolve as ``okay_nabu``.
    """
    try:
        model = normalize_wake_model(model)
        overrides = mode_overrides(available=available)
        if model in overrides:
            return overrides[model]
        overrides_norm = {normalize_wake_model(k): v for k, v in overrides.items()}
        if model in overrides_norm:
            return overrides_norm[model]
        return DEFAULT_MODE_MAP.get(model, MODE_EXPRESSIVE_CHAT)
    except Exception:
        log.exception("mode_for(%r) failed — defaulting to expressive_chat",
                      model)
        return MODE_EXPRESSIVE_CHAT


def effective_modes(available: dict | None = None) -> dict[str, str]:
    """{model: routed mode} for every routable bundled model (the WebUI
    table view). Action words and the stop word are excluded — they never
    reach mode resolution."""
    names = _available_names(available)
    skip = _action_words() | {STOP_WORD_NAME}
    return {n: mode_for(n, available=available)
            for n in sorted(names) if n not in skip}


def set_mode(model: str, mode: str, available: dict | None = None) -> dict:
    """WebUI write path: re-point ONE wake model's mode (FAMILY POST rides
    this; ValueErrors become 400s).

    Raises ValueError on: an unknown mode, an unknown model, the stop word,
    or an action wake-word (those dispatch before mode resolution — see
    module docstring). An explicit ``expressive_chat`` entry is stored as
    written so it can override a non-chat default (hey_home_assistant).
    Returns the persisted document.
    """
    model = str(model).strip()
    mode = str(mode).strip()
    if mode not in MODES:
        raise ValueError(
            f"unknown mode {mode!r}; valid modes: {list(MODES)}")
    if model == STOP_WORD_NAME:
        raise ValueError(
            f"{STOP_WORD_NAME!r} is the always-on stop-word, not a routable "
            "wake model")
    if model in _action_words():
        raise ValueError(
            f"{model!r} is an ACTION wake-word (help/guard toggle) — it "
            "dispatches before persona/mode resolution and cannot be "
            "re-pointed to a chat mode")
    known = _available_names(available)
    if known and model not in known:
        raise ValueError(
            f"unknown wake model {model!r}; available: {sorted(known)}")
    doc = read() or {}
    # Keep only well-formed existing entries alongside the new one so a
    # corrupt hand-edit doesn't get re-persisted forever.
    doc = {str(k): str(v) for k, v in doc.items() if str(v) in MODES}
    doc[model] = mode
    _write(doc)
    log.info("mode-map persisted: %s -> %s (map now %s)", model, mode, doc)
    return doc
