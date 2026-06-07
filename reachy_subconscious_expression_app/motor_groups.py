"""Canonical motor-group + operational-mode model.

This module is the single source of truth for two things the rest of the app
reasons about informally today:

1. **Motor groups** — the robot's actuators split into three independently
   ownable groups: ``BASE`` (body yaw), ``HEAD`` (pitch/roll/yaw, commanded as a
   4x4 pose), and ``ANTENNA`` (left + right). The operator's mental model is
   "in guard I mostly want to drive BASE; detections drive HEAD; antennas only
   move for expressions".

2. **Mode → group ownership** — which operational mode drives which groups, and
   which thread is the sole writer. This makes the *exclusivity that already
   exists* (single-owner ``motor_lock`` + the guard motor-pause) explicit and
   testable, so a future change that would let two owners command the same group
   ("=disaster") fails a test instead of the hardware.

This module is descriptive/canonical: it does NOT itself command motors or
change runtime behaviour. It is safe to import anywhere. The enforcement still
lives in ``guardian/orchestrator.py`` (the ``_guard_motor_paused`` pause +
``_subconscious_motor_busy`` handshake) and ``motor_lock.py`` (the cross-thread/
cross-process single-owner lock); the constants here document and verify it.
"""

from __future__ import annotations

from enum import Enum


class MotorGroup(str, Enum):
    """Independently ownable actuator groups."""
    BASE = "base"        # body_yaw — the turntable the whole robot sits on
    HEAD = "head"        # pitch/roll/yaw, commanded via a 4x4 pose (goto_pose)
    ANTENNA = "antenna"  # the two antennas (left, right)


# Conceptual joint membership. HEAD is pose-controlled (the daemon runs the
# Stewart-platform IK), so its "joints" are the abstract pitch/roll/yaw axes
# rather than the raw leg angles in the watchdog file.
GROUP_JOINTS: dict[MotorGroup, tuple[str, ...]] = {
    MotorGroup.BASE: ("body_yaw",),
    MotorGroup.HEAD: ("head_pitch", "head_roll", "head_yaw"),
    MotorGroup.ANTENNA: ("antenna_left", "antenna_right"),
}


class Mode(str, Enum):
    """Operational modes. CHAT/GUARD/SLEEP map to guardian lifecycle states;
    NOTIFICATION is an overlay that runs through the subconscious (and is
    motor-suppressed while GUARD owns the motors)."""
    SLEEP = "sleep"               # dormant; motors disabled; wake-word armed
    IDLE = "idle"                 # awake, not conversing; subconscious ambient
    CHAT = "chat"                 # live conversation; subconscious drives motion
    GUARD = "guard"               # sentry patrol; patrol thread is sole driver
    NOTIFICATION = "notification"  # announcement overlay via the subconscious


class Control(str, Enum):
    """How a mode treats a motor group."""
    DRIVES = "drives"          # actively commands this group
    SUPPRESSED = "suppressed"  # deliberately holds it still (could, but won't)
    DISABLED = "disabled"      # motors de-energised


# Which THREAD is the sole motor writer in each mode (None = no writer).
MODE_OWNER: dict[Mode, str | None] = {
    Mode.SLEEP: None,
    Mode.IDLE: "subconscious",
    Mode.CHAT: "subconscious",
    Mode.GUARD: "patrol",
    Mode.NOTIFICATION: "subconscious",
}


# The control matrix: per mode, what happens to each group.
#
#   IDLE/CHAT  — subconscious drives everything (head+base via expressions,
#                antennas via the noise-follow idle + expression flicks).
#   GUARD      — patrol drives BASE (pan) + HEAD (look/track/alert); antennas
#                are SUPPRESSED (the subconscious that owns them is motor-paused).
#   NOTIFY     — when not guarding, announcements can animate (DRIVES); under
#                guard the subconscious is TTS-only, so motors are SUPPRESSED
#                (captured here as the not-guarding case; see notes below).
#   SLEEP      — all groups DISABLED.
MODE_MOTOR_CONTROL: dict[Mode, dict[MotorGroup, Control]] = {
    Mode.SLEEP: {
        MotorGroup.BASE: Control.DISABLED,
        MotorGroup.HEAD: Control.DISABLED,
        MotorGroup.ANTENNA: Control.DISABLED,
    },
    Mode.IDLE: {
        MotorGroup.BASE: Control.DRIVES,
        MotorGroup.HEAD: Control.DRIVES,
        MotorGroup.ANTENNA: Control.DRIVES,
    },
    Mode.CHAT: {
        MotorGroup.BASE: Control.DRIVES,
        MotorGroup.HEAD: Control.DRIVES,
        MotorGroup.ANTENNA: Control.DRIVES,
    },
    Mode.GUARD: {
        MotorGroup.BASE: Control.DRIVES,
        MotorGroup.HEAD: Control.DRIVES,
        MotorGroup.ANTENNA: Control.SUPPRESSED,
    },
    Mode.NOTIFICATION: {
        MotorGroup.BASE: Control.DRIVES,
        MotorGroup.HEAD: Control.DRIVES,
        MotorGroup.ANTENNA: Control.DRIVES,
    },
}


# The core safety property: at most ONE thread drives a given motor group at
# any instant. There are exactly two motor-owner threads — ``subconscious`` and
# ``patrol`` (guard). The invariant is upheld because GUARD (the only
# patrol-owned mode) can never be a motor owner at the same time as any
# subconscious-owned mode:
#   * guard wake-word is ignored mid-conversation (CHAT), and guard exits on
#     sleep — so GUARD ⊥ CHAT;
#   * entering guard motor-pauses the subconscious (IDLE/CHAT/NOTIFICATION),
#     resuming it only once the patrol is confirmed stopped — so GUARD ⊥ {IDLE,
#     NOTIFICATION} as well (a notification under guard is TTS-only).
# Modes that share an owner (e.g. IDLE/CHAT/NOTIFICATION all = subconscious)
# serialize on that single thread, so they never collide and are NOT exclusive.
_SUBCONSCIOUS_MOTOR_MODES = (Mode.IDLE, Mode.CHAT, Mode.NOTIFICATION)
EXCLUSIVE_MODE_PAIRS: frozenset[frozenset[Mode]] = frozenset(
    frozenset({Mode.GUARD, m}) for m in _SUBCONSCIOUS_MOTOR_MODES
)


# ---- helpers -------------------------------------------------------------

def joints(group: MotorGroup) -> tuple[str, ...]:
    """Conceptual joint names in a group."""
    return GROUP_JOINTS[group]


def group_of(joint: str) -> MotorGroup | None:
    """Reverse lookup: which group a joint name belongs to (or None)."""
    for g, names in GROUP_JOINTS.items():
        if joint in names:
            return g
    return None


def owner(mode: Mode) -> str | None:
    """The sole motor-writer thread for a mode (None when motors are idle/off)."""
    return MODE_OWNER[mode]


def drives(mode: Mode) -> set[MotorGroup]:
    """Groups a mode actively commands."""
    return {g for g, c in MODE_MOTOR_CONTROL[mode].items() if c is Control.DRIVES}


def control_of(mode: Mode, group: MotorGroup) -> Control:
    """How ``mode`` treats ``group``."""
    return MODE_MOTOR_CONTROL[mode][group]


def motors_live(mode: Mode) -> bool:
    """True if any group is energised + driven in this mode."""
    return bool(drives(mode))


def overlap(a: Mode, b: Mode) -> set[MotorGroup]:
    """Groups BOTH modes would drive — the set a dual-owner bug could collide
    on. By design this only matters for non-exclusive pairs; exclusive pairs
    never run simultaneously, so their overlap is moot (see :func:`exclusive`)."""
    return drives(a) & drives(b)


def exclusive(a: Mode, b: Mode) -> bool:
    """Whether two modes are mutually exclusive as motor owners by design."""
    return frozenset({a, b}) in EXCLUSIVE_MODE_PAIRS


# ---- live lock status (drives the WebUI motor-lock diagram) ---------------

class LockState(str, Enum):
    """Live state of a motor group for the lock diagram."""
    DRIVING = "driving"    # a process is commanding it RIGHT NOW
    LOCKED = "locked"      # owned/held by a process (can't be used by others), still
    DISABLED = "disabled"  # motors de-energised (sleep)


def current_mode(state: str | None, guard_engaged: bool) -> Mode:
    """Map the live guardian state + guard flag to an operational Mode.

    ``state`` is the guardian state string (from ``read_guardian_state``);
    ``guard_engaged`` is its ``guard_mode_engaged`` flag. Guard wins because the
    patrol owns the motors regardless of the underlying IDLE/awake state."""
    if guard_engaged:
        return Mode.GUARD
    s = (state or "").upper()
    if s == "SLEEPING":
        return Mode.SLEEP
    if s in {"LISTENING", "THINKING", "SPEAKING", "MUTED"}:
        return Mode.CHAT
    return Mode.IDLE


def lock_status(mode: Mode, *, primitive_active: bool) -> dict[MotorGroup, dict]:
    """Per-group live lock snapshot for the diagram: ``{group: {owner, state}}``.

    ``owner`` is the holding thread ("subconscious"/"patrol"/None); ``state`` is
    a :class:`LockState`. This is intentionally coarse — it reflects which
    process holds the motor lock plus whether a primitive is playing. Finer
    per-group activity (e.g. exactly which groups a given primitive moves) is a
    follow-up that needs the primitive's joint metadata.

    Behaviour the operator expects:
      * GUARD → BASE is always locked by the patrol (it pans); HEAD + ANTENNA
        are locked by the patrol too, and shown DRIVING while an expression /
        track / reset is in flight.
      * CHAT/IDLE → the subconscious owns all three; DRIVING while a primitive
        plays, otherwise LOCKED (it holds the motor lock).
      * SLEEP → everything DISABLED, no owner.
    """
    out: dict[MotorGroup, dict] = {}
    own = owner(mode)
    for g in MotorGroup:
        ctrl = MODE_MOTOR_CONTROL[mode][g]
        if ctrl is Control.DISABLED or own is None:
            out[g] = {"owner": None, "state": LockState.DISABLED}
            continue
        if mode is Mode.GUARD and g is MotorGroup.BASE:
            # Patrol pans the base continuously — treat as always driving.
            out[g] = {"owner": own, "state": LockState.DRIVING}
            continue
        state = LockState.DRIVING if primitive_active else LockState.LOCKED
        out[g] = {"owner": own, "state": state}
    return out
