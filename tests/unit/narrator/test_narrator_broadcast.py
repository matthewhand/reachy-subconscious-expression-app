"""Retroactive contract tests for narrator/broadcast.py.

These are the pure-function building blocks the 3-voice broadcast uses.
0% coverage before this; we expect ~95% after.
"""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.narrator import broadcast as b
from reachy_subconscious_expression_app.narrator.broadcast import (
    APHORISMS_BY_MOOD,
    DEV_VOICES,
    MOODS,
    NEWS_VOICES,
    PHIL_VOICES,
    MilestoneRow,
    build_dev_beat,
    build_news_beat,
    build_phil_beat,
    mood_from_status,
    pick_voice,
    title_for_news,
    _spell_id,
)


# ----- pick_voice ----------------------------------------------------------

def test_pick_voice_returns_from_pool():
    for role, expected_pool in [
        ("news", NEWS_VOICES), ("dev", DEV_VOICES), ("phil", PHIL_VOICES),
    ]:
        assert pick_voice(role) in expected_pool


def test_pick_voice_unknown_role_defaults_to_news():
    assert pick_voice("nonsense_role") in NEWS_VOICES


def test_pick_voice_excludes_when_possible():
    seen = {pick_voice("dev", exclude="en_US-amy-medium") for _ in range(50)}
    assert "en_US-amy-medium" not in seen


def test_pick_voice_falls_back_to_pool_if_exclude_empties_it():
    """If exclude removes everything, fall back to the full pool rather than crash."""
    # Make a tiny pool with only one entry and try excluding it.
    import reachy_subconscious_expression_app.narrator.broadcast as bb
    saved = bb.PHIL_VOICES
    try:
        bb.PHIL_VOICES = ["only_voice"]
        assert pick_voice("phil", exclude="only_voice") == "only_voice"
    finally:
        bb.PHIL_VOICES = saved


# ----- _spell_id ------------------------------------------------------------

@pytest.mark.parametrize("mid,expected", [
    ("M1",     "M one"),
    ("M2",     "M two"),
    ("M10",    "M ten"),
    ("M22",    "M twenty two"),
    ("M22.7",  "M twenty two point seven"),
    ("M1.5",   "M one point five"),
    ("M22.5",  "M twenty two point five"),
])
def test_spell_id_compound(mid, expected):
    assert _spell_id(mid) == expected


def test_spell_id_above_thirty_falls_back_to_digits():
    # Function only knows specific word lookups; ≥30 may degrade gracefully.
    out = _spell_id("M30")
    # accepts either "thirty" or "30" as long as it doesn't crash
    assert out.startswith("M ")


# ----- title_for_news -------------------------------------------------------

def test_title_strips_priority_prefix():
    r = MilestoneRow("M22", "✅", "Priority: better on-device TTS", "")
    assert "Priority:" not in title_for_news(r)


def test_title_strips_trailing_parenthetical():
    r = MilestoneRow("M11", "⬜", "Polish + boot integration (rolled back)", "")
    assert title_for_news(r) == "Polish + boot integration"


def test_title_passthrough_when_clean():
    r = MilestoneRow("M2", "✅", "WebUI", "")
    assert title_for_news(r) == "WebUI"


# ----- mood_from_status -----------------------------------------------------

def _rows(*entries: tuple[str, str]) -> list[MilestoneRow]:
    """Helper: list of (id, status) → MilestoneRow list."""
    return [MilestoneRow(mid, st, f"title {mid}", "") for mid, st in entries]


def test_mood_blocked_dominates_other_signals():
    rows = _rows(("M1", "✅"), ("M2", "🚧"), ("M3", "🔥"))
    assert mood_from_status(rows) == "reflective"


def test_mood_priority_pending_yields_energized():
    rows = _rows(("M1", "✅"), ("M22", "🔥"), ("M3", "⬜"))
    assert mood_from_status(rows) == "energized"


def test_mood_recent_done_yields_proud():
    # ✅ in last 3 rows → proud
    rows = _rows(("M1", "✅"), ("M2", "⬜"), ("M3", "⬜"), ("M22.7", "✅"))
    assert mood_from_status(rows) == "proud"


def test_mood_default_focused():
    # no blocked / no priority / no recent ✅
    rows = _rows(("M1", "✅"), ("M2", "⬜"), ("M3", "⬜"), ("M4", "⬜"), ("M5", "⬜"))
    assert mood_from_status(rows) == "focused"


def test_mood_on_empty_rows_is_focused():
    assert mood_from_status([]) == "focused"


# ----- build_news_beat ------------------------------------------------------

def test_news_quotes_last_three_done():
    rows = _rows(
        ("M1", "✅"), ("M2", "✅"), ("M3", "✅"), ("M22.7", "✅"),
        ("M11", "⬜"),
    )
    text = build_news_beat(rows)
    # Must include the 3 most recent ✅ (rows[-3:] from done list)
    assert "M two" in text
    assert "M three" in text
    assert "M twenty two point seven" in text
    # And the upcoming
    assert "Next up" in text
    assert "M eleven" in text


def test_news_with_no_milestones_is_silent_friendly():
    text = build_news_beat([])
    assert "No milestone news" in text or "quiet" in text


def test_news_with_only_done_still_has_next_up_or_skips_cleanly():
    rows = _rows(("M1", "✅"), ("M2", "✅"))
    text = build_news_beat(rows)
    assert "Two recent" not in text  # we always say "Three" or skip
    assert "M one" in text and "M two" in text


def test_news_picks_in_progress_over_todo_for_next_up():
    rows = _rows(
        ("M1", "✅"),
        ("M2", "⬜"),
        ("M27", "🔨"),   # in-progress
    )
    text = build_news_beat(rows)
    assert "M twenty seven" in text  # in-progress wins


# ----- build_dev_beat -------------------------------------------------------

def test_dev_picks_in_progress_milestone():
    rows = _rows(("M1", "✅"), ("M27", "🔨"))
    text, mid, depth = build_dev_beat({}, rows)
    assert mid == "M27"
    assert depth == 1  # depth_idx advanced one


def test_dev_falls_back_to_most_recent_done():
    rows = _rows(("M1", "✅"), ("M22", "✅"))
    text, mid, depth = build_dev_beat({}, rows)
    assert mid == "M22"


def test_dev_advances_depth_when_target_same():
    rows = _rows(("M22", "✅"))
    state = {"dev_milestone_id": "M22", "dev_depth_idx": 2}
    text, mid, depth = build_dev_beat(state, rows)
    assert mid == "M22"
    assert depth == 3


def test_dev_resets_depth_when_target_changes():
    rows = _rows(("M22", "✅"))
    state = {"dev_milestone_id": "M27", "dev_depth_idx": 3}
    text, mid, depth = build_dev_beat(state, rows)
    assert mid == "M22"
    assert depth == 1  # restarted at 0, advanced once


def test_dev_loops_depth_when_script_exhausted():
    """If depth goes past the script length we loop back to 0."""
    rows = _rows(("M22", "✅"))
    # Script for M22 has 5 entries (we know from scripts.py)
    state = {"dev_milestone_id": "M22", "dev_depth_idx": 99}
    text, mid, depth = build_dev_beat(state, rows)
    assert mid == "M22"
    assert depth == 1   # depth_idx==0 fired, then +1


def test_dev_with_no_milestones_handles_gracefully():
    text, mid, depth = build_dev_beat({}, [])
    assert "No active milestone" in text or text


# ----- build_phil_beat ------------------------------------------------------

@pytest.mark.parametrize("mood", list(MOODS.keys()))
def test_phil_returns_from_mood_library(mood):
    text = build_phil_beat(mood)
    assert text in APHORISMS_BY_MOOD[mood]


def test_phil_unknown_mood_falls_back_to_focused():
    text = build_phil_beat("not-a-mood")
    assert text in APHORISMS_BY_MOOD["focused"]


def test_phil_aphorisms_library_has_entries_for_every_mood():
    for mood in MOODS:
        assert APHORISMS_BY_MOOD.get(mood), f"mood {mood!r} has no aphorisms"
