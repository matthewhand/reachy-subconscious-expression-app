"""Wake-model resolution + person-detect-on-wake helpers (M19/M67).

S3 split: extracted verbatim from orchestrator.py (PURE re-org, ZERO
behaviour change). orchestrator.py re-exports every public name so all
existing import paths (``guardian.orchestrator.resolve_wake_models``, etc.)
remain valid.

Singletons ``_guard_detector`` / ``_guard_vision_llm`` and their getters
deliberately STAY in orchestrator.py — tests patch them via
``orch._guard_vision_llm = None`` which requires them to live there.
``_det_to_dict`` is co-located here because it is purely the Detection
→ dict serialiser (no singleton dependency).
"""

from __future__ import annotations

import logging
import os
import time
from typing import Callable

from ..core import live_contracts
from ..core.capabilities import GUARD_WAKE_MODEL
from ..wakewords import armed_set as wake_armed_set
from ..wakewords import registry as wakeword_registry
from ..wakewords.registry import DEFAULT_WAKE

log = logging.getLogger("guardian")


def _det_to_dict(d) -> dict:
    """Serialize a ``guard.vision.Detection`` to a JSON-safe gallery sidecar dict.

    Defensive on the field name (``confidence`` vs ``score``) so it survives a
    detector that exposes either; bbox is coerced to a plain list.
    """
    conf = getattr(d, "confidence", None)
    if conf is None:
        conf = getattr(d, "score", 0.0)
    bbox = getattr(d, "bbox", None)
    return {
        "label": getattr(d, "label", "?"),
        "confidence": round(float(conf), 3),
        "bbox": list(bbox) if bbox is not None else None,
        "source": getattr(d, "source", None),
    }


# Short, varied utterances the robot speaks on wake so it doesn't become
# the same "Hello." every single time. Kept tight (<=4 syllables) so the
# user gets the ack fast — the goal is "I heard you", not a speech.
# Sequenced via the module-level _GREETING_CURSOR so adjacent wakes pick
# different lines; on every wake we advance one position. Persona-agnostic
# today (M26 persona voice still applies to whichever line is picked).
WAKE_GREETINGS: tuple[str, ...] = (
    "Yes?",
    "I'm here.",
    "What's up?",
    "Mm-hm?",
    "Go ahead.",
    "Listening.",
    "Yeah?",
)
_GREETING_CURSOR: list[int] = [0]  # mutable container so module-level updates persist


def _next_wake_greeting() -> str:
    """Pick the next greeting in sequence. Module-level cursor advances on
    each call so adjacent wakes pick different lines (cheaper than tracking
    "last shown" + random-with-exclusion). Wraps around the tuple."""
    idx = _GREETING_CURSOR[0] % len(WAKE_GREETINGS)
    _GREETING_CURSOR[0] = (idx + 1) % len(WAKE_GREETINGS)
    return WAKE_GREETINGS[idx]


# ---- M19: person-detect-on-wake "Human!" greeting --------------------------
#
# On a GENUINE wake, best-effort grab the most-recent camera frame, run the
# existing guard person-detector (guard/vision.TieredDetector — reused, NOT
# re-implemented), and if a person is visible PREPEND a short greeting variant
# to the wake-greeting that's already enqueued ("Human! <persona line>").
#
# Ships DARK: flag-gated OFF by default so it can be verified live by the
# operator later. The whole path is best-effort + time-bounded — any camera /
# detector failure, a stale/missing frame, or the detection overrunning its
# budget degrades SILENTLY to the normal greeting and NEVER delays or blocks
# the wake path.
#
# Frame source + availability constraint: the cheapest read-only frame is the
# latest-JPEG live contract (``live_contracts.read_camera_frame`` ->
# /tmp/reachy-camera-frame.jpg). That file is only WRITTEN by the guard patrol
# (M86 ``_capture_frame``), so a fresh frame exists only when guard mode is or
# was recently engaged. Outside guard mode no recent frame is available and the
# greeting degrades to normal — there is no separate camera reader here (this
# module owns no robot connection; opening one would violate the M1.7 single
# motor/camera owner). The frame is age-bounded (REACHY_WAKE_PERSON_GREETING_MAX_AGE_S)
# so a long-stale guard frame can't trigger a spurious "Human!" greeting.

# Spoken variants prepended when a person is detected on wake. Kept SHORT — the
# point is an instant "I see you" before the persona's own line. Sequenced so
# adjacent person-wakes don't repeat the same word.
WAKE_PERSON_GREETINGS: tuple[str, ...] = (
    "Human!",
    "Oh, hello!",
    "There you are!",
    "Hello there!",
)
_PERSON_GREETING_CURSOR: list[int] = [0]

# Labels from the tiered detector that mean "a person is present". The Haar
# fast pass emits the coarse face/body labels; YOLO emits the precise "person"
# (see guard/vision.summarise._spoken_label, which maps all three -> person).
_PERSON_LABELS: frozenset[str] = frozenset({"person", "face", "body"})

# Default time budget (seconds) for the WHOLE best-effort detect — grab frame +
# decode + run the detector. The detection runs on a short-lived worker thread
# and the wake path waits at most this long; if it overruns we drop the result
# and proceed with the plain greeting. Kept small so a wake is never perceptibly
# delayed. Env-tunable.
WAKE_PERSON_GREETING_BUDGET_S_DEFAULT = 0.8
# Max age (seconds) of the published camera frame for it to count as "recent".
# Outside guard mode the frame file is absent or stale; this guards against an
# old guard-session frame triggering a spurious greeting. Env-tunable.
WAKE_PERSON_GREETING_MAX_AGE_S_DEFAULT = 5.0


def _wake_person_greeting_enabled() -> bool:
    """Whether the M19 person-detect-on-wake greeting is ON. DEFAULT OFF.

    Read fresh from ``REACHY_WAKE_PERSON_GREETING`` at call time (house pattern,
    cf. autosleep / the guard cadence reads) so an operator can flip it live
    without a restart. Ships dark — anything but an explicit truthy value keeps
    the historical wake greeting byte-for-byte unchanged."""
    return os.environ.get(
        "REACHY_WAKE_PERSON_GREETING", "").strip().lower() in (
        "1", "true", "yes", "on")


def _wake_person_budget_s() -> float:
    """Best-effort detect budget (seconds), read fresh from env. Falls back to
    the default on a missing/malformed value; never raises."""
    try:
        val = float(os.environ.get(
            "REACHY_WAKE_PERSON_GREETING_BUDGET_S",
            WAKE_PERSON_GREETING_BUDGET_S_DEFAULT))
        return val if val > 0 else WAKE_PERSON_GREETING_BUDGET_S_DEFAULT
    except (TypeError, ValueError):
        return WAKE_PERSON_GREETING_BUDGET_S_DEFAULT


def _wake_person_max_age_s() -> float:
    """Max camera-frame age (seconds) to count as recent. Read fresh from env;
    falls back to the default on a missing/malformed value; never raises."""
    try:
        val = float(os.environ.get(
            "REACHY_WAKE_PERSON_GREETING_MAX_AGE_S",
            WAKE_PERSON_GREETING_MAX_AGE_S_DEFAULT))
        return val if val > 0 else WAKE_PERSON_GREETING_MAX_AGE_S_DEFAULT
    except (TypeError, ValueError):
        return WAKE_PERSON_GREETING_MAX_AGE_S_DEFAULT


def _next_person_greeting() -> str:
    """Pick the next person-present greeting variant in sequence (wraps)."""
    idx = _PERSON_GREETING_CURSOR[0] % len(WAKE_PERSON_GREETINGS)
    _PERSON_GREETING_CURSOR[0] = (idx + 1) % len(WAKE_PERSON_GREETINGS)
    return WAKE_PERSON_GREETINGS[idx]


def _read_recent_camera_frame(
    *,
    frame_reader: "Callable[[], bytes | None] | None" = None,
    clock: "Callable[[], float] | None" = None,
    mtime_reader: "Callable[[], float | None] | None" = None,
) -> "object | None":
    """Read the latest published camera JPEG and decode it to a BGR ndarray,
    iff it is RECENT (younger than the max-age cap). Returns the decoded frame
    or ``None`` (missing/stale/unreadable/undecodable). Never raises.

    ``frame_reader`` returns the raw JPEG bytes (defaults to the live-contract
    reader). ``mtime_reader`` returns the frame's mtime epoch-seconds (defaults
    to stat of the contract file). ``clock`` is ``time.time`` by default. All
    three are injected in tests so the path runs offline + deterministically.
    """
    reader = frame_reader or live_contracts.read_camera_frame
    now_fn = clock or time.time

    # Freshness gate first — cheap stat, avoids decoding a stale frame.
    try:
        if mtime_reader is not None:
            mtime = mtime_reader()
        else:
            p = live_contracts.camera_frame_file()
            mtime = p.stat().st_mtime if p.exists() else None
    except OSError:
        mtime = None
    if mtime is None:
        return None
    try:
        if now_fn() - float(mtime) > _wake_person_max_age_s():
            return None
    except (TypeError, ValueError):
        return None

    try:
        jpeg = reader()
    except Exception:  # noqa: BLE001 — frame read must never break the wake path
        log.debug("M19: camera frame read raised (non-fatal)", exc_info=True)
        return None
    if not jpeg:
        return None
    try:
        import cv2
        import numpy as np
        arr = np.frombuffer(jpeg, dtype=np.uint8)
        frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    except Exception:  # noqa: BLE001 — decode must never break the wake path
        log.debug("M19: camera frame decode raised (non-fatal)", exc_info=True)
        return None
    if frame is None or getattr(frame, "size", 0) == 0:
        return None
    return frame


def _detections_have_person(detections) -> bool:
    """True iff any detection carries a person-ish label (person/face/body)."""
    try:
        return any(
            getattr(d, "label", None) in _PERSON_LABELS for d in detections
        )
    except TypeError:
        return False


# Default armed wake-word set. We arm the primary personas by default.
# `hey_luna` is disabled by default (triggers too many false alarms).
# `alexa` is the special Guard-mode ACTION wake-word (not a persona summon).
# `stop` is the stop-word (not a persona summon) and is excluded here.
# Override via the REACHY_WAKE_MODELS env var (CSV) or the Wake Words tab in
# the WebUI (persisted to wake-armed.json); unknown names warn + skip,
# all-unknown falls back to [DEFAULT_WAKE] so the listener always starts.
DEFAULT_WAKE_MODELS: list[str] = [
    DEFAULT_WAKE,           # okay_nabu  -> Nabu   (default)
    "okay_computer",       # okay_computer -> Computer
    "hey_mycroft",         # -> Mycroft
    "hey_home_assistant",  # -> Casey
    "choo_choo_homie",     # -> Homie
    # M86 — `alexa` is armed as the Guard-mode ACTION wake-word (not a persona
    # summon): saying it toggles the watchful patrol on/off. See
    # capabilities.GUARD_WAKE_MODEL + Guardian._handle_guard_wake. It is
    # deliberately NOT advertised as a persona in build_capability_announcement
    # (mirrors how okay_computer is excluded as the help word).
    "alexa",               # -> Lex (or Guard mode if GUARD_WAKE_MODEL == "alexa")
    *( [GUARD_WAKE_MODEL] if GUARD_WAKE_MODEL and GUARD_WAKE_MODEL != "alexa" else [] ),
    # NOTE: `hey_monster` (-> Boris) is intentionally NOT armed. Its bundled
    # .tflite is incompatible with the microWakeWord runtime (pymicro_wakeword)
    # — every audio chunk raises `ValueError: can only convert an array of size
    # 1 to a Python scalar` (output tensor size != 1), so it can never fire and
    # floods the log. Boris stays selectable manually on the Personas tab;
    # re-arm once a working model ships (tracked in STATUS M67 notes).
]


def resolve_wake_models(
    env_value: str | None = None,
    available: dict | None = None,
) -> list[str]:
    """Resolve the armed wake-model list. Precedence (M67):

        file-backed armed-set (``wakewords.armed_set``, WebUI-managed)
          > ``REACHY_WAKE_MODELS`` env (CSV)
          > ``DEFAULT_WAKE_MODELS``

    Respects the chosen "library" (micro/open) from armed-set: only models
    for the current library are returned (via filtered list_models).

    The file override is validated + default-first ordered by
    ``armed_set.armed_override``; an unusable file (absent / corrupt / no
    valid names) falls through to the historical env chain. Env parsing:
    empty / unset → ``DEFAULT_WAKE_MODELS``; unknown names log WARN and are
    dropped; if every name is unknown, falls back to ``[DEFAULT_WAKE]`` so
    the listener can still start (better one model than none). Passing an
    explicit ``env_value`` (tests) skips the file override — it asks
    specifically for the env-parse behaviour.
    """
    lib = wake_armed_set.effective_library()
    if env_value is None:
        # M67 — the operator's file-backed armed-set wins over everything.
        try:
            file_set = wake_armed_set.armed_override(available=available)
        except Exception:
            log.exception("armed-set file read failed; falling back to env")
            file_set = None
        if file_set is not None:
            return file_set
        env_value = os.environ.get("REACHY_WAKE_MODELS", "")
    raw = [tok.strip() for tok in env_value.split(",") if tok.strip()]
    if not raw:
        # default also filtered by library
        avail = available or wakeword_registry.list_models(library=lib)
        return [n for n in DEFAULT_WAKE_MODELS if n in set(avail.keys())] or [DEFAULT_WAKE]
    if available is None:
        try:
            available = wakeword_registry.list_models(library=lib)
        except Exception:
            log.exception("could not list wake models for validation; "
                          "using requested set as-is")
            return raw
    known = set(available.keys())
    broken = wake_armed_set.BROKEN_MODELS
    valid: list[str] = []
    for name in raw:
        if name in broken:
            log.warning(
                "REACHY_WAKE_MODELS: known-broken model %r — skipping (%s)",
                name, broken[name],
            )
        elif name in known:
            valid.append(name)
        else:
            log.warning(
                "REACHY_WAKE_MODELS: unknown wake model %r — skipping "
                "(have %s for lib=%s)", name, sorted(known), lib,
            )
    if not valid:
        log.warning(
            "REACHY_WAKE_MODELS=%r had no valid names; falling back to [%s]",
            env_value, DEFAULT_WAKE,
        )
        return [DEFAULT_WAKE]
    return valid
