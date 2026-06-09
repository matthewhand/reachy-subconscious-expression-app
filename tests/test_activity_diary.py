"""Tests for the activity diary (expression/dance log + head end-state) and
its WebUI routes."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app import activity_diary as d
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
                   source="ambient", intent="calm")
    got = d.read_activities()
    assert got["count"] == 1
    e = got["entries"][0]
    assert e["primitive"] == "simple_nod"
    assert e["mode"] == "subconscious"
    assert e["head"]["pitch_deg"] == 0.0
    assert e["facing_down"] is False


def test_facing_down_flag_set_when_nose_down(diary_file, down_head):
    d.log_activity(primitive="big_bow", kind="dance", mode="guard", source="guard")
    e = d.read_activities()["entries"][0]
    assert e["facing_down"] is True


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
    assert "Curation summary" in r.text
    assert "/diary/summary" in r.text
    assert "/diary/data" in r.text


def test_diary_tab_in_nav(client):
    r = client.get("/overview")
    assert r.status_code == 200
    assert 'href="/diary"' in r.text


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
    assert any(row["primitive"] == "big_bow" for row in rows)
