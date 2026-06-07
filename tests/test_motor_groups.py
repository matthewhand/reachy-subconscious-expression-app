"""Tests for the canonical motor-group + mode-ownership model.

These lock in the operator's invariants: every joint belongs to exactly one
group, every mode has a defined control for every group, and no two modes that
can be active at once both DRIVE the same group ("=disaster")."""

from __future__ import annotations

from reachy_subconscious_expression_app import motor_groups as mg
from reachy_subconscious_expression_app.motor_groups import Control, Mode, MotorGroup


def test_every_group_has_joints():
    for g in MotorGroup:
        assert mg.joints(g), f"{g} has no joints"


def test_joints_partition_cleanly():
    """No joint appears in two groups; reverse lookup is consistent."""
    seen: set[str] = set()
    for g in MotorGroup:
        for j in mg.joints(g):
            assert j not in seen, f"{j} in more than one group"
            seen.add(j)
            assert mg.group_of(j) is g


def test_group_of_unknown_is_none():
    assert mg.group_of("no_such_joint") is None


def test_every_mode_defines_control_for_every_group():
    for m in Mode:
        for g in MotorGroup:
            assert isinstance(mg.control_of(m, g), Control)


def test_sleep_disables_all_groups():
    for g in MotorGroup:
        assert mg.control_of(Mode.SLEEP, g) is Control.DISABLED
    assert mg.owner(Mode.SLEEP) is None
    assert mg.motors_live(Mode.SLEEP) is False


def test_guard_drives_base_and_head_suppresses_antenna():
    assert mg.drives(Mode.GUARD) == {MotorGroup.BASE, MotorGroup.HEAD}
    assert mg.control_of(Mode.GUARD, MotorGroup.ANTENNA) is Control.SUPPRESSED
    assert mg.owner(Mode.GUARD) == "patrol"


def test_chat_drives_all_via_subconscious():
    assert mg.drives(Mode.CHAT) == set(MotorGroup)
    assert mg.owner(Mode.CHAT) == "subconscious"


def test_exclusive_pairs_are_symmetric():
    assert mg.exclusive(Mode.CHAT, Mode.GUARD)
    assert mg.exclusive(Mode.GUARD, Mode.CHAT)
    assert mg.exclusive(Mode.IDLE, Mode.GUARD)


def test_notification_exclusive_with_guard_not_with_chat():
    # As a MOTOR OWNER, notification is suppressed under guard → exclusive with
    # GUARD. It shares the subconscious owner with CHAT, so they serialize on
    # one thread and are NOT exclusive.
    assert mg.exclusive(Mode.NOTIFICATION, Mode.GUARD)
    assert not mg.exclusive(Mode.NOTIFICATION, Mode.CHAT)


def test_same_owner_modes_are_not_exclusive():
    """Modes that share an owner thread serialize, so they are never exclusive."""
    subc = [m for m in Mode if mg.owner(m) == "subconscious"]
    for i, a in enumerate(subc):
        for b in subc[i + 1:]:
            assert not mg.exclusive(a, b)


def test_cross_owner_motor_modes_must_be_exclusive():
    """The core safety invariant: any two motor-driving modes with DIFFERENT
    owner threads must be mutually exclusive — otherwise two threads could
    command the same group at once ("=disaster")."""
    motor_modes = [m for m in Mode if mg.motors_live(m)]
    for i, a in enumerate(motor_modes):
        for b in motor_modes[i + 1:]:
            if mg.owner(a) == mg.owner(b):
                continue  # same thread → serialized, safe
            assert mg.exclusive(a, b), (
                f"{a} ({mg.owner(a)}) and {b} ({mg.owner(b)}) drive motors on "
                f"different threads and overlap on {mg.overlap(a, b)} but are "
                "not declared exclusive")
