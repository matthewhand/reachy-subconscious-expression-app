"""Unit tests for the guard camera black-frame heal state machine
(`_guard_black_heal_decision`). The heal re-acquires daemon media when the
camera pipeline stalls into all-black frames — vacation robustness so an
unattended guard recovers a dead camera on its own. Pure function, no I/O.
"""
import pytest

from reachy_subconscious_expression_app.guardian.orchestrator import (
    GUARD_BLACK_MEAN,
    GUARD_BLACK_RUN,
    GUARD_HEAL_COOLDOWN_S,
    _guard_black_heal_decision as decide,
    _guard_label_blacklist,
)

BLACK = 0.0
BRIGHT = 120.0          # a normal lit-room frame


def test_healthy_frame_resets_run():
    # A bright frame zeroes any accumulated black run and never heals.
    assert decide(BRIGHT, 5, 0.0, 100.0) == (0, 0.0, False)


def test_dark_night_room_is_not_black():
    # A merely-dark room (mean well above the black floor) is HEALTHY — we must
    # not re-acquire media all night just because the lights are off.
    dark = GUARD_BLACK_MEAN + 25.0
    assert decide(dark, 2, 0.0, 100.0) == (0, 0.0, False)


def test_black_floor_is_inclusive_healthy():
    # mean == GUARD_BLACK_MEAN counts as healthy (strictly-below is "black").
    assert decide(GUARD_BLACK_MEAN, 2, 0.0, 100.0) == (0, 0.0, False)


def test_single_black_frame_tolerated():
    # One (or any run shorter than GUARD_BLACK_RUN) black frame just increments.
    run, last_t, do = decide(BLACK, 0, 0.0, 100.0)
    assert (run, last_t, do) == (1, 0.0, False)


def test_run_reaches_threshold_then_heals():
    # Walk the run up to the threshold; the frame that hits GUARD_BLACK_RUN with
    # the cooldown elapsed (last_t=0, now=100 >> 30) triggers a re-acquire.
    run, last_t, do = 0, 0.0, False
    now = 100.0
    for _ in range(GUARD_BLACK_RUN - 1):
        run, last_t, do = decide(BLACK, run, last_t, now)
        assert do is False
    run, last_t, do = decide(BLACK, run, last_t, now)
    assert run == GUARD_BLACK_RUN
    assert do is True
    assert last_t == now            # heal timestamp stamped to now


def test_cooldown_blocks_immediate_reheal():
    # Just healed at t=100; another black frame 20 s later (< cooldown) must NOT
    # re-acquire even though the run is long.
    now = 100.0 + (GUARD_HEAL_COOLDOWN_S - 10.0)
    run, last_t, do = decide(BLACK, GUARD_BLACK_RUN, 100.0, now)
    assert do is False
    assert last_t == 100.0          # unchanged — no new acquire


def test_cooldown_elapsed_allows_reheal():
    # Same situation but past the cooldown — heal again and re-stamp.
    now = 100.0 + GUARD_HEAL_COOLDOWN_S + 1.0
    run, last_t, do = decide(BLACK, GUARD_BLACK_RUN, 100.0, now)
    assert do is True
    assert last_t == now


def test_label_blacklist_defaults_to_cat_and_face(monkeypatch):
    # Default blacklist is "cat, face" — both are frequent false positives on
    # this camera (operator asked to add 'face' alongside 'cat').
    monkeypatch.delenv("REACHY_GUARD_LABEL_BLACKLIST", raising=False)
    assert _guard_label_blacklist() == frozenset({"cat", "face"})


def test_label_blacklist_env_override_csv_lowercased(monkeypatch):
    monkeypatch.setenv("REACHY_GUARD_LABEL_BLACKLIST", "Cat, Dog ,  TV ")
    assert _guard_label_blacklist() == frozenset({"cat", "dog", "tv"})


def test_label_blacklist_empty_env_disables(monkeypatch):
    monkeypatch.setenv("REACHY_GUARD_LABEL_BLACKLIST", "")
    assert _guard_label_blacklist() == frozenset()


def test_recovery_then_relapse():
    # Black run -> heal -> camera recovers (bright resets) -> later relapse heals
    # again immediately (cooldown long elapsed). Models a real recover/relapse.
    _, t1, do1 = decide(BLACK, GUARD_BLACK_RUN - 1, 0.0, 100.0)
    assert do1 is True and t1 == 100.0
    # camera recovers
    run, t2, do2 = decide(BRIGHT, GUARD_BLACK_RUN, t1, 150.0)
    assert (run, do2) == (0, False) and t2 == t1
    # relapse well after cooldown -> heals again
    run, t3, do3 = 0, t2, False
    later = 100.0 + GUARD_HEAL_COOLDOWN_S + 100.0
    for _ in range(GUARD_BLACK_RUN):
        run, t3, do3 = decide(BLACK, run, t3, later)
    assert do3 is True and t3 == later
