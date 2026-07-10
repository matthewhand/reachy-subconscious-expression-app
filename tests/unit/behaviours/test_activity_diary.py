"""Tests for the activity diary (expression/dance log + head end-state) and
its WebUI routes."""

from __future__ import annotations

import importlib
import json
import time

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.behaviours import activity_diary as d
from reachy_subconscious_expression_app.webui import server


@pytest.fixture
def diary_file(tmp_path, monkeypatch):
    """Isolate the diary to a temp file via the env override."""
    p = tmp_path / "activity-diary.jsonl"
    monkeypatch.setenv(d.DIARY_FILE_ENV, str(p))
    return p


@pytest.fixture
def level_head(monkeypatch):
    """Pin the head end-state to a level pose (pitch 0, tilt 0)."""
    monkeypatch.setattr(d, "_read_head_end_state",
                        lambda: {"pitch_deg": 0.0, "tilt_deg": 0.0,
                                 "roll_deg": 0.0, "yaw_deg": 0.0})


@pytest.fixture
def down_head(monkeypatch):
    """Pin the head end-state to a nose-down pose past the facing-down threshold."""
    monkeypatch.setattr(d, "_read_head_end_state",
                        lambda: {"pitch_deg": -30.0, "tilt_deg": 30.0,
                                 "roll_deg": 0.0, "yaw_deg": 0.0})


def test_log_and_read_roundtrip(diary_file, level_head):
    d.log_activity(primitive="simple_nod", kind="emotion", mode="subconscious",
                   source="ambient", intent="calm", sound_played=True)
    got = d.read_activities()
    assert got["count"] == 1
    e = got["entries"][0]
    assert e["primitive"] == "simple_nod"
    assert e["mode"] == "subconscious"
    assert e["head"]["pitch_deg"] == 0.0
    assert e["facing_down"] is False
    assert e["sound_played"] is True


def test_sound_played_in_summary(diary_file, level_head):
    """Curation summary aggregates sidecar SFX plays per primitive."""
    d.log_activity(primitive="laugh", kind="emotion", mode="subconscious",
                   sound_played=True)
    d.log_activity(primitive="laugh", kind="emotion", mode="subconscious",
                   sound_played=False)
    d.log_activity(primitive="laugh", kind="emotion", mode="subconscious",
                   sound_played=True)
    # Legacy row without sound_played must not skew the rate denominator
    d.log_activity(primitive="laugh", kind="emotion", mode="subconscious")
    rows = d.summarize()
    row = next(r for r in rows if r["primitive"] == "laugh")
    assert row["sound_known_count"] == 3
    assert row["sound_played_count"] == 2
    assert row["sound_play_rate"] == 0.67
    assert row["count"] == 4


def test_facing_down_flag_set_when_nose_down(diary_file, down_head):
    d.log_activity(primitive="big_bow", kind="dance", mode="guard", source="guard")
    e = d.read_activities()["entries"][0]
    assert e["facing_down"] is True


def test_tilted_flag_around_threshold(diary_file, monkeypatch):
    """abs(roll) strictly past TILTED_DEG (default 15) flags ``tilted`` in
    either direction; at or under the threshold it stays False."""
    for roll, expect in [(-15.5, True), (15.5, True), (15.0, False), (-14.5, False)]:
        monkeypatch.setattr(d, "_read_head_end_state",
                            lambda roll=roll: {"pitch_deg": 0.0, "roll_deg": roll,
                                               "yaw_deg": 0.0, "tilt_deg": abs(roll)})
        d.log_activity(primitive="lean", kind="emotion", mode="subconscious")
        e = d.read_activities()["entries"][0]  # newest first
        assert e["tilted"] is expect, f"roll={roll}"


def test_tilted_deg_env_override(diary_file, monkeypatch):
    """REACHY_DIARY_TILTED_DEG retunes the tilted threshold. It is read at
    import time, so reload the module to pick it up (and to restore it)."""
    monkeypatch.setenv("REACHY_DIARY_TILTED_DEG", "5")
    importlib.reload(d)
    try:
        assert d.TILTED_DEG == 5.0
        monkeypatch.setattr(d, "_read_head_end_state",
                            lambda: {"pitch_deg": 0.0, "roll_deg": 8.0,
                                     "yaw_deg": 0.0, "tilt_deg": 8.0})
        # 8° is under the default 15° but past the overridden 5°.
        d.log_activity(primitive="wiggle", kind="emotion", mode="subconscious")
        assert d.read_activities()["entries"][0]["tilted"] is True
    finally:
        monkeypatch.delenv("REACHY_DIARY_TILTED_DEG")
        importlib.reload(d)
        assert d.TILTED_DEG == 15.0


def test_read_is_newest_first(diary_file, level_head):
    d.log_activity(primitive="first", kind="emotion", mode="subconscious")
    d.log_activity(primitive="second", kind="emotion", mode="subconscious")
    entries = d.read_activities()["entries"]
    assert [e["primitive"] for e in entries] == ["second", "first"]


def test_summary_verdict_avoid_when_mostly_down(diary_file, down_head):
    for _ in range(3):
        d.log_activity(primitive="risky_dance", kind="dance", mode="guard")
    rows = d.summarize()
    row = next(r for r in rows if r["primitive"] == "risky_dance")
    assert row["count"] == 3
    assert row["facing_down_rate"] == 1.0
    assert row["verdict"] == "avoid"


def test_summary_verdict_safe_when_level(diary_file, level_head):
    d.log_activity(primitive="gentle_nod", kind="emotion", mode="subconscious")
    row = next(r for r in d.summarize() if r["primitive"] == "gentle_nod")
    assert row["verdict"] == "safe"
    assert row["facing_down_rate"] == 0.0
    assert row["tilted_rate"] == 0.0
    assert row["off_neutral_rate"] == 0.0


def test_summary_off_neutral_rate_no_double_count(diary_file, monkeypatch):
    """off_neutral_rate is the per-entry OR of facing_down/tilted: a down
    entry + a tilted entry + a BOTH entry + a level one = 3/4, not 4/4."""
    poses = iter([
        {"pitch_deg": -30.0, "roll_deg": 0.0},    # facing down only
        {"pitch_deg": 0.0, "roll_deg": 25.0},     # tilted only
        {"pitch_deg": -30.0, "roll_deg": -26.0},  # both — counts once
        {"pitch_deg": 0.0, "roll_deg": 0.0},      # neutral
    ])
    monkeypatch.setattr(d, "_read_head_end_state", lambda: next(poses))
    for _ in range(4):
        d.log_activity(primitive="mix", kind="dance", mode="guard")
    row = next(r for r in d.summarize() if r["primitive"] == "mix")
    assert row["facing_down_rate"] == 0.5
    assert row["tilted_rate"] == 0.5
    assert row["off_neutral_rate"] == 0.75
    assert row["worst_roll_deg"] == -26.0  # largest |roll|, sign kept
    assert row["verdict"] == "avoid"


def test_summary_verdict_driven_by_tilt_alone(diary_file, monkeypatch):
    """A move whose pitch is always fine but that sometimes ends tilted
    sideways must still be flagged — the verdict follows off_neutral_rate."""
    poses = iter([
        {"pitch_deg": 0.0, "roll_deg": 20.0},  # tilted, pitch fine
        {"pitch_deg": 0.0, "roll_deg": 0.0},
        {"pitch_deg": 0.0, "roll_deg": 0.0},
    ])
    monkeypatch.setattr(d, "_read_head_end_state", lambda: next(poses))
    for _ in range(3):
        d.log_activity(primitive="side_lean", kind="emotion", mode="subconscious")
    row = next(r for r in d.summarize() if r["primitive"] == "side_lean")
    assert row["facing_down_rate"] == 0.0
    assert row["off_neutral_rate"] == 0.33
    assert row["verdict"] == "sometimes"


def test_summary_handles_legacy_entries_without_roll(diary_file):
    """Entries written before roll/tilted were recorded must not crash the
    summary — missing keys count as not-tilted and contribute no roll stats."""
    legacy = {"ts": round(time.time(), 3), "primitive": "old_nod",
              "kind": "emotion", "mode": "subconscious",
              "head": {"pitch_deg": -20.0, "tilt_deg": 20.0},
              "facing_down": True}
    diary_file.write_text(json.dumps(legacy) + "\n")
    row = next(r for r in d.summarize() if r["primitive"] == "old_nod")
    assert row["facing_down_rate"] == 1.0
    assert row["tilted_rate"] == 0.0
    assert row["off_neutral_rate"] == 1.0
    assert row["mean_roll_deg"] is None
    assert row["worst_roll_deg"] is None
    assert row["verdict"] == "avoid"


def test_log_never_raises_on_bad_head(diary_file, monkeypatch):
    """A failing head read must not propagate into the motor path."""
    def boom():
        raise RuntimeError("watchdog down")
    monkeypatch.setattr(d, "_read_head_end_state", boom)
    # Should swallow the error and not write a broken line.
    d.log_activity(primitive="x", kind="emotion", mode="subconscious")
    assert d.read_activities()["count"] == 0


def test_trim_keeps_newest_max_entries(diary_file, level_head, monkeypatch):
    """Once the file grows past TRIM_TRIGGER lines, the lazy trim rewrites it
    with only the newest MAX_ENTRIES — verified with tiny constants so the
    test doesn't have to write thousands of lines."""
    monkeypatch.setattr(d, "TRIM_TRIGGER", 10)
    monkeypatch.setattr(d, "MAX_ENTRIES", 5)
    # 11 appends: the 11th pushes the file past the trigger (11 > 10).
    for i in range(11):
        d.log_activity(primitive=f"prim_{i}", kind="emotion", mode="subconscious")
    lines = diary_file.read_text().splitlines()
    assert len(lines) == 5
    got = d.read_activities()
    assert got["count"] == 5
    # Newest-first: the survivors are the LAST five written (prim_10..prim_6).
    assert [e["primitive"] for e in got["entries"]] == \
        [f"prim_{i}" for i in range(10, 5, -1)]


def test_no_trim_below_trigger(diary_file, level_head, monkeypatch):
    """At or below TRIM_TRIGGER lines nothing is rewritten — the append path
    stays cheap and every entry survives."""
    monkeypatch.setattr(d, "TRIM_TRIGGER", 10)
    monkeypatch.setattr(d, "MAX_ENTRIES", 5)
    for i in range(10):  # exactly the trigger — len(lines) <= TRIM_TRIGGER
        d.log_activity(primitive=f"prim_{i}", kind="emotion", mode="subconscious")
    assert len(diary_file.read_text().splitlines()) == 10


def test_euler_from_null_quat_returns_none():
    """A zero-norm quaternion can't be decomposed — must return None, not NaN
    or a ZeroDivisionError."""
    assert d._euler_deg_from_quat([0.0, 0.0, 0.0, 0.0]) is None


def test_log_activity_completes_with_null_quat_head_pose(diary_file, monkeypatch):
    """A head pose carrying a null/zero quat (e.g. daemon glitch) must not
    break the diary: the entry is still written, just without euler angles or
    the facing_down flag."""
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.subconscious.motor_state."
        "read_joint_positions",
        lambda path=None: {"head_pose": {"quat": [0.0, 0.0, 0.0, 0.0],
                                         "pos": [0.0, 0.0, 0.0]}},
    )
    d.log_activity(primitive="nod", kind="emotion", mode="subconscious")
    got = d.read_activities()
    assert got["count"] == 1
    e = got["entries"][0]
    # Raw pose recorded; no decomposed angles, no facing_down verdict.
    assert e["head"]["quat"] == [0.0, 0.0, 0.0, 0.0]
    assert "pitch_deg" not in e["head"]
    assert "facing_down" not in e


# ---- WebUI routes --------------------------------------------------------

@pytest.fixture
def client():
    return TestClient(server.app)


def test_diary_tab_renders(client):
    r = client.get("/diary")
    assert r.status_code == 200
    assert 'data-testid="diary-page"' in r.text
    assert "Curation summary" in r.text
    assert "/diary/summary" in r.text
    assert "/diary/data" in r.text
    assert "Worst roll" in r.text
    assert "Off-neutral rate" in r.text
    assert "SFX" in r.text
    assert "sound_played" in r.text
    assert "sfxRate" in r.text
    assert 'data-testid="topbar-diary"' in r.text


def test_diary_recent_activity_is_capped_with_show_all_toggle(client):
    """Recent log is capped (pageSize) with show-all + visible/total count."""
    r = client.get("/diary")
    assert r.status_code == 200
    assert "pageSize: 25" in r.text
    assert 'data-testid="diary-log-toggle"' in r.text
    assert 'data-testid="diary-log-count"' in r.text
    assert "'(showing ' + visible.length + ' of ' + count + ')'" in r.text
    assert 'x-for="(e, i) in visible"' in r.text
    assert 'data-testid="diary-log-empty"' in r.text


def test_diary_icon_in_topbar_not_main_nav(client):
    """Diary is a topbar icon; no main-nav tab bar on home."""
    r = client.get("/glance")
    assert r.status_code == 200
    assert 'data-testid="topbar-diary"' in r.text
    assert 'href="/diary"' in r.text
    assert 'data-testid="top-nav"' not in r.text


def test_diary_data_endpoint_shape(client, diary_file, level_head):
    d.log_activity(primitive="simple_nod", kind="emotion", mode="subconscious")
    r = client.get("/diary/data")
    assert r.status_code == 200
    body = r.json()
    assert body["count"] == 1
    assert body["entries"][0]["primitive"] == "simple_nod"


def test_diary_summary_endpoint_shape(client, diary_file, down_head):
    d.log_activity(primitive="big_bow", kind="dance", mode="guard")
    r = client.get("/diary/summary")
    assert r.status_code == 200
    rows = r.json()["rows"]
    row = next(row for row in rows if row["primitive"] == "big_bow")
    assert row["off_neutral_rate"] == 1.0
    assert "worst_roll_deg" in row
