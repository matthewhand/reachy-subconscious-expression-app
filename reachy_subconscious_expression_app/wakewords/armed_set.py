"""M67 — file-backed wake-word armed-set + default-model choice.

The WebUI Wake Words tab arms/disarms models live; this module owns the
persisted operator choice. It is deliberately a pure STORE — no listener,
no guardian import (the guardian imports us) — so the precedence chain
stays in one obvious place:

    file (this module)  >  user setting wake_words  >  REACHY_WAKE_WORDS
    / REACHY_WAKE_MODELS env  >  DEFAULT_WAKE_MODELS (okay_nabu only)

``guardian.orchestrator.resolve_wake_models()`` consults
:func:`armed_override` first and only falls through to its historical
env/defaults logic when this returns ``None``.

Storage: ``~/.local/state/reachy/wake-armed.json`` (XDG persistent state via
``state_paths.persistent_path``; env-overridable ``REACHY_WAKE_ARMED_FILE``
for tests/ops). The armed set is operator CONFIG that must survive a Pi
reboot — NOT tmpfs telemetry — hence the persistent family, same call as
night_volume / personas. The path is resolved at CALL time (not import) so
per-test env redirection always wins regardless of import order (the
personas-file lesson, conftest 2026-06-05).

File shape (hand-editable):

    {"armed": ["okay_nabu", "hey_mycroft", ...], "default": "okay_nabu", "library": "microWakeWord"}

Writes are atomic (tmp + ``os.replace``, the motor_state/night_volume
pattern) so the guardian's change-detection poll can never read a torn
file. Change detection: the guardian compares :func:`file_signature`
(mtime_ns, size) once a second and re-arms the listener on change — see
``Guardian._poll_wake_armed_set`` for the documented re-arm latency.

Validation policy (route 400s ride these ValueErrors):
  * the armed list may never be EMPTY — at least one model must stay armed
    (a robot with zero wake-words is unwakeable by voice; pinned behaviour).
  * names must exist in the bundled registry.
  * ``stop`` is the stop-word, not a wake model — never armable.
  * ``hey_monster`` is KNOWN BROKEN (its bundled .tflite is incompatible
    with the pymicro_wakeword runtime: every chunk raises ``ValueError:
    can only convert an array of size 1 to a Python scalar``) — never
    armable until a replacement model ships; surfaced as a broken badge
    in the UI instead.
  * ``default`` (when given) must be a member of the armed list.

A hand-edited file is read FORGIVINGLY: unknown / broken / stop names are
dropped with a WARN; if nothing valid remains (or the list is empty / the
JSON is corrupt) the override is treated as ABSENT and resolution falls
back to env/defaults — a typo can never leave the robot deaf.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from ..core.state_paths import persistent_path as _persistent_path
from . import registry as wakeword_registry
from .registry import STOP_WORD_NAME

log = logging.getLogger("wake-armed-set")

ENV_FILE = "REACHY_WAKE_ARMED_FILE"
BASENAME = "wake-armed.json"

# Known-broken bundled models: name -> human explanation (shown in the UI
# badge + the 400 body). Do NOT try to load these; arming is refused.
BROKEN_MODELS: dict[str, str] = {
    "hey_monster": (
        "bundled .tflite is incompatible with the microWakeWord (pymicro_wakeword) "
        "runtime (result.item() raises 'can only convert an array of size 1 to a "
        "Python scalar' on every chunk) — needs a replacement model before "
        "Boris is wake-summonable"
    ),
    "hey_luna": (
        "false-fires too often with nobody present (removed from defaults in "
        "7ab48b0); kept out of the armed set so a persisted wake-armed.json "
        "cannot re-enable it"
    ),
}


def armed_file() -> Path:
    """Resolve the store path at call time (env override > XDG state dir)."""
    return _persistent_path(ENV_FILE, BASENAME)


def _available_names(available: dict | None = None, library: str | None = None) -> set[str]:
    """Names of actually-present model files (the validation universe)."""
    if available is None:
        try:
            available = wakeword_registry.list_models(library=library)
        except Exception:
            log.exception("could not list wake models for validation")
            return set()
    return set(available.keys())


def read() -> dict | None:
    """Raw parsed store file, or None when absent/corrupt (non-fatal)."""
    p = armed_file()
    try:
        if p.exists():
            d = json.loads(p.read_text())
            if isinstance(d, dict):
                return d
            log.warning("%s is not a JSON object — ignoring", p)
    except Exception:
        log.warning("%s unreadable — ignoring", p, exc_info=True)
    return None


# Wakeword library / backend choice. Stored in the same armed file under
# "library". "microWakeWord" (TFLite via pymicro_wakeword — default, Pi/embedded
# friendly) vs "openWakeWord" (ONNX via pyopen_wakeword — higher accuracy but
# more CPU). The listener/registry picks the loader per armed model, but a
# global preference lets the UI filter available models and guide the user.
SUPPORTED_LIBRARIES = ("microWakeWord", "openWakeWord")
DEFAULT_LIBRARY = "microWakeWord"


def _write(d: dict) -> None:
    """Atomic write (tmp + replace) so readers never see a torn file."""
    p = armed_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as _f:
        _f.write(json.dumps(d, indent=2))
        _f.flush()
        os.fsync(_f.fileno())
    os.replace(tmp, p)


def armed_override(available: dict | None = None) -> list[str] | None:
    """The file-backed armed list, validated + default-first ordered.

    Returns ``None`` when there is NO usable override (file absent, corrupt,
    ``armed`` missing/not-a-list, or nothing valid survived filtering) so
    the caller falls through to the env/defaults chain. Unknown, broken and
    stop-word names in a hand-edited file are dropped with a WARN.

    Respects the stored "library" (effective_library()) by only considering
    models of that library (via filtered available).

    Ordering: the stored ``default`` (when armed) is moved to the FRONT —
    the listener exposes ``model_names[0]`` as its back-compat
    ``.model_name`` and the guardian mirrors it as ``.wake_model``, so
    "default" and "first" stay one concept.
    """
    d = read()
    if d is None:
        return None
    raw = d.get("armed")
    if not isinstance(raw, list) or not raw:
        if raw is not None:
            log.warning("%s: 'armed' must be a non-empty list — ignoring "
                        "override, falling back to env/defaults", armed_file())
        return None
    lib = effective_library()
    known = _available_names(available, library=lib)
    valid: list[str] = []
    for name in raw:
        name = str(name).strip()
        if not name or name in valid:
            continue
        if name in BROKEN_MODELS:
            log.warning("armed-set file lists known-broken model %r — "
                        "dropping (%s)", name, BROKEN_MODELS[name])
            continue
        if name == STOP_WORD_NAME:
            log.warning("armed-set file lists the stop-word %r — dropping "
                        "(it is always loaded, never a wake model)", name)
            continue
        if known and name not in known:
            log.warning("armed-set file lists unknown model %r — dropping "
                        "(have %s for library=%s)", name, sorted(known), lib)
            continue
        valid.append(name)
    if not valid:
        log.warning("armed-set file had no valid names — ignoring override, "
                    "falling back to env/defaults")
        return None
    default = d.get("default")
    if isinstance(default, str) and default in valid:
        valid.remove(default)
        valid.insert(0, default)
    return valid


def default_override() -> str | None:
    """The stored default model name, or None (no file / no choice)."""
    d = read()
    if d is None:
        return None
    default = d.get("default")
    return default if isinstance(default, str) and default.strip() else None


def library_override() -> str | None:
    """The stored preferred wakeword library, or None if absent/invalid."""
    d = read()
    if d is None:
        return None
    lib = d.get("library")
    if isinstance(lib, str) and lib.strip() in SUPPORTED_LIBRARIES:
        return lib.strip()
    return None


def effective_library() -> str:
    """Effective library to use for filtering / UI (stored > default)."""
    return library_override() or DEFAULT_LIBRARY


def effective_default(resolved: list[str]) -> str:
    """The default model given the RESOLVED armed list: the stored choice
    when it is actually armed, else the list head (matches the listener's
    ``.model_name`` back-compat semantics). ``resolved`` must be non-empty."""
    stored = default_override()
    if stored in resolved:
        return stored  # type: ignore[return-value]
    return resolved[0]


def set_armed(armed: list[str], default: str | None = None,
              library: str | None = None,
              available: dict | None = None) -> dict:
    """WebUI write path: validate + persist the armed set (+ default + library).

    Raises ValueError (the route 400s with the message) on: empty list,
    unknown name, the stop-word, a known-broken model (hey_monster / hey_luna — with
    the incompatibility explanation), or a default outside the armed set.
    `library` if given must be one of SUPPORTED_LIBRARIES.
    The armed list is filtered to the (target) library.
    Returns the persisted document.
    """
    cleaned: list[str] = []
    for name in armed:
        name = str(name).strip()
        if name and name not in cleaned:
            cleaned.append(name)
    if not cleaned:
        raise ValueError(
            "refusing to disarm ALL wake models — at least one must stay "
            "armed or the robot cannot be woken by voice")
    target_lib = library or effective_library()
    known = _available_names(available, library=target_lib)
    if not known:
        raise ValueError(
            f"refusing to write armed set: no known models available "
            f"for library={target_lib!r} — cannot validate names")
    for name in list(cleaned):
        if name in BROKEN_MODELS:
            raise ValueError(
                f"{name!r} cannot be armed: {BROKEN_MODELS[name]}")
        if name == STOP_WORD_NAME:
            raise ValueError(
                f"{STOP_WORD_NAME!r} is the always-on stop-word, not an "
                "armable wake model")
        if known and name not in known:
            # Hard-reject unknown names on the write path (WebUI / POST) so
            # typos surface as 400s. File-read path still drops unknown names
            # forgivingly so a hand-edited store cannot brick wake routing.
            raise ValueError(
                f"unknown wake model {name!r} (not in library={target_lib})")
    if not cleaned:
        raise ValueError(
            f"after filtering for library={target_lib}, no armed models left")
    if default is not None:
        default = default.strip()
        if default not in cleaned:
            raise ValueError(
                f"default {default!r} must be one of the armed models "
                f"{cleaned}")
    # Start from current (to preserve library when only updating armed/default)
    doc = read() or {}
    doc["armed"] = cleaned
    if default is not None:
        doc["default"] = default
    if library is not None:
        library = library.strip()
        if library not in SUPPORTED_LIBRARIES:
            raise ValueError(
                f"unknown library {library!r}; supported: {SUPPORTED_LIBRARIES}")
        doc["library"] = library
    _write(doc)
    log.info("armed-set persisted: armed=%s default=%s library=%s",
             cleaned, doc.get("default"), doc.get("library"))
    return doc


def file_signature() -> tuple[int, int] | None:
    """Cheap change-detection token: (mtime_ns, size), or None when absent.

    The guardian polls this once a second; any write (atomic replace) bumps
    mtime_ns so a content change is never missed, and file deletion flips
    the signature to None (reverting resolution to env/defaults)."""
    try:
        st = armed_file().stat()
        return (st.st_mtime_ns, st.st_size)
    except FileNotFoundError:
        return None
    except Exception:
        log.debug("armed-set stat failed (non-fatal)", exc_info=True)
        return None
