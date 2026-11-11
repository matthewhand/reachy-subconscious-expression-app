"""Guard patrol configuration readers and constants.

S3 split: extracted verbatim from orchestrator.py (PURE re-org, ZERO
behaviour change). orchestrator.py re-exports every public name so all
existing import paths (``guardian.orchestrator.GUARD_BLACK_MEAN``, etc.)
remain valid.
"""

from __future__ import annotations

import os
from pathlib import Path


# Path the conscious thread (conv app, M11) writes to on every user/assistant
# event. Guardian reads its mtime for the inactivity watchdog. For M8 we tolerate
# the file not existing (treat as if no activity yet).
ACTIVITY_FILE = Path(os.environ.get(
    "REACHY_ACTIVITY_FILE", "/tmp/reachy-activity.ts"
))

DEFAULT_T_IDLE_SLEEP_S = float(os.environ.get("IDLE_SLEEP_SECONDS", "300"))  # 5 min
DEFAULT_T_SHUTDOWN_S = 10.0  # graceful subconscious shutdown timeout
# M24/bug1 — how long the patrol thread bound-waits for the subconscious to
# finish an in-flight motor-write before issuing its OWN first motor command on
# guard ENTER. A non-tts_only subconscious play_move blocks ~2-6s (single- vs
# multi-stage); cap at 6s so a wedged/slow write can't stall the patrol forever.
# The wait ends early the instant the subconscious clears its motor-busy flag.
GUARD_ENTER_MOTOR_WAIT_S_DEFAULT = 6.0


def _guard_enter_motor_wait_s() -> float:
    """Bound for the guard ENTER motor-idle barrier, read fresh from env.

    Read at call time (like _guard_cadence) so tests can run the barrier fast and
    an operator can tune it without re-import. Env:
    REACHY_GUARD_ENTER_MOTOR_WAIT_S. A malformed value falls back to the default
    (this gate must never wedge guard ENTER)."""
    try:
        return float(os.environ.get("REACHY_GUARD_ENTER_MOTOR_WAIT_S",
                                    GUARD_ENTER_MOTOR_WAIT_S_DEFAULT))
    except (TypeError, ValueError):
        return GUARD_ENTER_MOTOR_WAIT_S_DEFAULT


# M77 — how often the supervisor checks the subconscious thread is alive and
# respawns it if it died (e.g. a transient ReachyMini connection drop). The
# subconscious is an in-process daemon thread with no systemd Restart=, so the
# guardian must watch it itself.
SUBCONSCIOUS_SUPERVISE_INTERVAL_S = float(
    os.environ.get("REACHY_SUBCONSCIOUS_SUPERVISE_S", "5"))

# M62 — folded-app wake-word lockout grace. In the folded app the conv loop
# runs continuously while the guardian sits in IDLE, so the state-machine
# disarm in wake() (which only fires SLEEPING->LISTENING) never runs and the
# wake-word would stay armed for the whole conversation — letting the robot's
# own TTS false-trigger it and contending with conv's own VAD for the mic.
# Instead we drive the arm state off the conversation-activity heartbeat
# (conv_activity): while a conversation touchpoint is fresher than this window
# the wake-word is disarmed; once the chat goes quiet past it the wake-word
# re-arms so the user can summon by voice again. Mirrors the subconscious
# motor-nap grace (REACHY_CONV_NAP_GRACE_S) so the two ride the same cadence.
WAKE_DISARM_CONV_GRACE_S = float(
    os.environ.get("REACHY_CONV_NAP_GRACE_S", "120"))

# M86 — guard patrol cadence defaults. Settle time after a pan before
# capturing, and the base inter-move backoff delay. Defaults match
# PatrolController's (2.0s each — a slow, deliberate sweep on this Pi). Read at
# call time via _guard_cadence() so tests can run the loop fast and an operator
# can tune the watch cadence without re-import. Env: REACHY_GUARD_SETTLE_S /
# REACHY_GUARD_BASE_DELAY_S.
GUARD_SETTLE_S_DEFAULT = 2.0
GUARD_BASE_DELAY_S_DEFAULT = 2.0

# Vacation robustness (M24.x) — an UNATTENDED guard must keep a live, healthy
# camera for the whole trip:
#  * Black-frame heal: if the camera pipeline stalls it returns all-black frames
#    forever. A short RUN of near-black frames (mean brightness below
#    GUARD_BLACK_MEAN — well under a merely-dark night room, which still reads
#    ~30/255) triggers a throttled media re-acquire that restarts the pipeline.
#  * Smooth stream: between pans the patrol thread (the SOLE camera reader, so no
#    new concurrency) refreshes the live contract every GUARD_STREAM_PERIOD_S so
#    the MJPEG view stays fluid instead of stepping once per ~6 s sweep.
GUARD_BLACK_MEAN = 6.0          # mean BGR < this == "black" (a glitch, not night)
GUARD_BLACK_RUN = 3            # consecutive black frames before we heal
GUARD_HEAL_COOLDOWN_S = 30.0   # min seconds between camera re-acquires
GUARD_STREAM_PERIOD_S = 0.35   # ~3 fps live-stream refresh between pans


# M101 — fire the idle vision pass (deep-pass backfill + burst summaries)
# once every this-many CAUGHT-UP patrol cycles. >1 so we don't run the LLM
# idle pass on every single sweep step; env-tunable for a faster converge.
def _guard_idle_vision_every() -> int:
    try:
        v = int(os.environ.get("REACHY_VISION_BACKFILL_EVERY_TICKS", "4"))
    except (TypeError, ValueError):
        v = 4
    return v if v >= 1 else 1


_GUARD_IDLE_VISION_EVERY = _guard_idle_vision_every()


def _guard_black_heal_decision(mean, run, last_t, now):
    """Pure black-frame-heal state machine (unit-tested in test_guard_heal.py).

    Given the current frame's mean brightness and the prior (run, last_t) heal
    state, return (new_run, new_last_t, should_acquire):
      * a frame at/above GUARD_BLACK_MEAN resets the run (camera is healthy);
      * a run of < GUARD_BLACK_RUN black frames is tolerated (single fluke);
      * once the run is long enough we re-acquire, but no more than once per
        GUARD_HEAL_COOLDOWN_S so we never hammer the daemon.
    """
    if mean >= GUARD_BLACK_MEAN:
        return 0, last_t, False
    run += 1
    if run < GUARD_BLACK_RUN:
        return run, last_t, False
    if now - last_t < GUARD_HEAL_COOLDOWN_S:
        return run, last_t, False
    return run, now, True


# Detection labels suppressed for announce / lock-on only. Gallery annotate
# still records them (issue #43). "cat" is a frequent false positive on this
# camera. ``face`` is never suppressed — Haar face boxes drive face-pitch
# centering. Override with a CSV in REACHY_GUARD_LABEL_BLACKLIST
# (case-insensitive; set it empty to disable).
GUARD_LABEL_BLACKLIST_DEFAULT = "cat"


def _guard_label_blacklist() -> frozenset:
    raw = os.environ.get("REACHY_GUARD_LABEL_BLACKLIST")
    if raw is None:
        raw = GUARD_LABEL_BLACKLIST_DEFAULT
    return frozenset(s.strip().lower() for s in raw.split(",") if s.strip())


def _guard_cadence() -> tuple[float, float]:
    """(settle_s, base_delay_s) for the guard patrol, read fresh from env."""
    settle = float(os.environ.get("REACHY_GUARD_SETTLE_S", GUARD_SETTLE_S_DEFAULT))
    base = float(os.environ.get("REACHY_GUARD_BASE_DELAY_S", GUARD_BASE_DELAY_S_DEFAULT))
    return settle, base


# Hard safety clamp on the base-yaw value sent to the SDK (radians). The gain
# (invert/calibration) can scale the command up, so cap it well inside a sane
# turntable range so a bad gain can never command a wild rotation. ~150 deg.
_PAN_ANGLE_MAX_RAD = 2.6


def _guard_body_yaw_inverted() -> bool:
    """Whether to NEGATE body_yaw before sending it to the SDK (default True).

    The live pan diagnostic showed the head settling at the OPPOSITE sign of the
    commanded body_yaw (commanded +0.30 -> head_pose_yaw -0.25), matching the
    operator's report that the pan controls felt uncontrollable and panoramas
    looked wrong — i.e. the base rotates opposite to the app's convention
    ('left' = positive yaw). We correct it at the single SDK command boundary so
    ALL pan paths (sweep, manual buttons, slider) agree, and the gallery still
    records the app-side yaw so the panorama layout stays consistent with the now
    physically-correct direction. Env-gated + default ON because logs alone
    cannot fully distinguish a real inversion from a benign head-pose frame
    convention: if the base now turns the WRONG way, set
    REACHY_GUARD_BODY_YAW_INVERT=0 and restart — no code change needed."""
    return os.environ.get("REACHY_GUARD_BODY_YAW_INVERT", "1").strip().lower() \
        not in ("0", "false", "no", "off")


def _guard_base_calibrate_enabled() -> bool:
    """Whether to run the camera-based base-yaw self-calibration on guard entry
    (env REACHY_GUARD_BASE_CALIBRATE, default ON). Set to 0 to skip the brief
    calibration sweep and use the invert-only default gain."""
    return os.environ.get("REACHY_GUARD_BASE_CALIBRATE", "1").strip().lower() \
        not in ("0", "false", "no", "off")
