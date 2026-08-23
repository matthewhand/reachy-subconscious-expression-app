"""Active mode — self-initiate a conversation on a noise-band breach (no wake word).

DEFAULT OFF (the robot listens + talks unprompted — a deliberate, privacy-
sensitive choice). When on, while the robot is awake-but-idle (state IDLE, not in
a chat / guard / sleep) the guardian watches the ambient-noise *classification*;
the instant the level **breaches upward** into a higher band — e.g. quiet ->
normal, someone just said "hello" — it plays a short chime and starts a
conversation exactly as if a wake-word had fired, with no spoken greeting.

Because a single word may only blip the meter for one sample, the trigger is the
upward EDGE (a transition to a higher band), not a sustained level — so it can
catch a one-word greeting.

The cost of that sensitivity is false triggers (a door, the TV). The safety net
is **camera presence**: only AFTER a noise trigger does the webcam come on (so it
is not watching during idle), and the robot uses its object detection to look for
a person. If it has not seen anyone for ``presence_grace_s`` (default 15 min,
configurable), the trigger was spurious — nobody is there — so it terminates the
conversation, turns the camera back off, returns to listening for the next noise
breach, and holds a ``cooldown_s`` lockout before it will self-engage again. A
person who is seen keeps the conversation alive (and the window re-arms from the
last sighting, so it also exits ``presence_grace_s`` after a person leaves).

This module owns the *policy* only — the persistent config + the pure breach /
presence-abort / cooldown predicates. The guardian wiring lives in
``guardian/active_controller.py`` (and orchestrator).

Detection is two-stage (Haar prelim for speed + optional LLM deep for
description). On first person: shock/surprised animation (prelim), then LLM
desc for TTS announce + Slack image post. Camera is enabled only after noise
breach (privacy).

Env override of the file path: ``REACHY_ACTIVE_MODE_FILE``.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from ..core.state_paths import persistent_path

log = logging.getLogger("active_mode")

# DEFAULT OFF — unprompted listening/talking must be opted into.
DEFAULT_ENABLED = False
# The breach must LAND in at least this band to fire. "normal" ignores the
# silent<->quiet drift of an idle room (HVAC, a fan) while still catching a clear
# spoken word; tune down to "quiet" for a hair-trigger.
DEFAULT_MIN_LEVEL = "normal"
# Seconds with NO person seen (by the webcam object detection) after self-
# engaging before the trigger is judged spurious and the conversation is exited.
# Default 15 min per the operator spec; configurable from the WebUI.
DEFAULT_PRESENCE_GRACE_S = 900.0
# Lockout after a spurious (no-person) self-trigger before it will fire again.
DEFAULT_COOLDOWN_S = 30.0
DANCE_ON_PERSON_DETECTION_DEFAULT = True

# Ambient-noise bands, quietest -> loudest (mirrors audio.ambient_noise).
NOISE_LEVELS: tuple[str, ...] = ("silent", "quiet", "normal", "loud", "very_loud")

ACTIVE_MODE_FILE: Path = persistent_path("REACHY_ACTIVE_MODE_FILE", "active-mode")


def _rank(level: str) -> int:
    """Ordinal of a noise band (unknown -> 0 = silent), for ordered comparison."""
    try:
        return NOISE_LEVELS.index(level)
    except ValueError:
        return 0


def _read() -> tuple[bool, str, float, float, bool]:
    """(enabled, min_level, presence_grace_s, cooldown_s, dance) from file, or defaults.

    A malformed/missing file reads back as the defaults (active mode OFF) so a
    corrupt config can never make the robot start talking on its own."""
    try:
        d = json.loads(ACTIVE_MODE_FILE.read_text())
        enabled = bool(d["enabled"])
        min_level = str(d["min_level"])
        grace = float(d["presence_grace_s"])
        cooldown = float(d["cooldown_s"])
        dance = bool(d.get("dance_on_person_detection", DANCE_ON_PERSON_DETECTION_DEFAULT))
    except (FileNotFoundError, OSError, ValueError, TypeError, KeyError):
        return (DEFAULT_ENABLED, DEFAULT_MIN_LEVEL,
                DEFAULT_PRESENCE_GRACE_S, DEFAULT_COOLDOWN_S, DANCE_ON_PERSON_DETECTION_DEFAULT)
    if min_level not in NOISE_LEVELS:
        min_level = DEFAULT_MIN_LEVEL
    if grace <= 0:
        grace = DEFAULT_PRESENCE_GRACE_S
    if cooldown < 0:
        cooldown = DEFAULT_COOLDOWN_S
    return enabled, min_level, grace, cooldown, dance


def config() -> tuple[bool, str, float, float, bool]:
    """Return ``(enabled, min_level, presence_grace_s, cooldown_s, dance_on_person_detection)``."""
    return _read()


def enabled() -> bool:
    """Whether active mode (self-initiate on noise breach) is on (default False)."""
    return _read()[0]


def min_level() -> str:
    """The lowest band an upward breach must reach to fire (default 'normal')."""
    return _read()[1]


def presence_grace_s() -> float:
    """Seconds with no person seen before exiting a self-trigger (default 900)."""
    return _read()[2]


def cooldown_s() -> float:
    """Lockout after a spurious self-trigger before re-engaging (default 30)."""
    return _read()[3]


def dance_on_person_detection() -> bool:
    """Whether to play dance animations when a person is detected after noise trigger in active mode.
    Default ON. Can be toggled from the Glance active panel."""
    return _read()[4]


def set_config(*, enabled: bool | None = None, min_level: str | None = None,
               presence_grace_s: float | None = None, cooldown_s: float | None = None,
               dance_on_person_detection: bool | None = None) -> bool:
    """Persist the active-mode config (atomic). Returns success.

    Omitted keys keep their current persisted value. ``min_level`` must be a
    known band; ``presence_grace_s`` > 0; ``cooldown_s`` >= 0. A bad request
    is rejected (False), leaving the prior file untouched."""
    cur = _read()
    try:
        en = bool(enabled) if enabled is not None else cur[0]
        lvl = str(min_level) if min_level is not None else cur[1]
        grace = float(presence_grace_s) if presence_grace_s is not None else cur[2]
        cooldown = float(cooldown_s) if cooldown_s is not None else cur[3]
        dance = bool(dance_on_person_detection) if dance_on_person_detection is not None else cur[4]
    except (TypeError, ValueError):
        return False
    if lvl not in NOISE_LEVELS or grace <= 0 or cooldown < 0:
        return False
    p = ACTIVE_MODE_FILE
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + f".tmp.{os.getpid()}")
        with open(tmp, "w", encoding="utf-8") as _f:
            _f.write(json.dumps({
                "enabled": en, "min_level": lvl,
                "presence_grace_s": grace, "cooldown_s": cooldown,
                "dance_on_person_detection": dance}))
            _f.flush()
            os.fsync(_f.fileno())
        os.replace(tmp, p)
        log.info("active-mode config set: enabled=%s min_level=%s "
                 "presence_grace_s=%s cooldown=%s dance=%s", en, lvl, grace, cooldown, dance)
        return True
    except OSError:
        log.warning("active_mode set_config write to %s failed", p, exc_info=True)
        return False


def is_upward_breach(prev_level: str, cur_level: str,
                     *, floor: str | None = None) -> bool:
    """True iff ``cur_level`` is a strictly higher band than ``prev_level`` AND
    reaches at least ``floor`` (defaults to the configured ``min_level``).

    Only the upward EDGE fires: while the level stays high (loud, loud, loud) the
    rank does not increase, so a continuously noisy room does not re-trigger —
    only the transition into a higher band does."""
    f = _rank(min_level() if floor is None else floor)
    return _rank(cur_level) > _rank(prev_level) and _rank(cur_level) >= f


def should_abort(last_person_seen_ts: float, now: float,
                 *, grace: float | None = None) -> bool:
    """True iff a self-engaged conversation should be abandoned as spurious —
    no person has been seen for ``presence_grace_s``.

    ``last_person_seen_ts`` is the LATER of the engage time and the most recent
    person sighting: so 'never seen' exits ``grace`` after engaging, and 'seen
    then left' exits ``grace`` after the last sighting."""
    g = presence_grace_s() if grace is None else grace
    return (now - last_person_seen_ts) >= g


def in_cooldown(last_abort_ts: float | None, now: float,
                *, cooldown: float | None = None) -> bool:
    """True iff a self-trigger is still locked out after a recent spurious one."""
    if last_abort_ts is None:
        return False
    cd = cooldown_s() if cooldown is None else cooldown
    return (now - last_abort_ts) < cd
