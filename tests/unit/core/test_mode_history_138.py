"""The Glance history keeps validated observations inside its disk and time bounds."""
import json

import pytest

from reachy_subconscious_expression_app.core import mode_history as history

NOW = 1_800_000_000



@pytest.fixture(autouse=True)
def history_clock(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(history, "time", SimpleNamespace(time=lambda: NOW + 6))


def test_unchanged_mode_and_policy_do_not_append():
    history.mode("statue", "boot", ts=NOW)
    history.mode("statue", "idle", ts=NOW + 1)
    history.mode("statue_rest", "motor_rest", ts=NOW + 2)
    history.policy("quiet", True, ts=NOW + 3)
    history.policy("quiet", True, ts=NOW + 4)
    history.policy("quiet", False, ts=NOW + 5)
    rows = history.read(now=NOW + 6, since_s=120)["events"]
    assert [(r["kind"], r.get("to"), r.get("active")) for r in rows] == [
        ("mode", "statue", None), ("mode", "statue_rest", None),
        ("quiet", None, True), ("quiet", None, False),
    ]
    assert rows[1]["from"] == "statue"
    assert rows[1]["reason"] == "motor_rest"


def test_24_hour_window_gets_one_anchor_per_state_and_no_old_wake():
    history.mode("sleep", "schedule", ts=NOW - 100)
    history.wake("wake_word", model="okay_nabu", score=0.92, ts=NOW - 98)
    history.policy("cap", True, volume_pct=24, ts=NOW - 90)
    history.policy("quiet", True, ts=NOW - 87)
    history.wake("wave", ts=NOW - 5)
    payload = history.read(now=NOW, since_s=20)
    assert [r["kind"] for r in payload["anchors"]] == ["mode", "cap", "quiet"]
    assert payload["events"] == [{"kind": "wake", "source": "wave", "ts": NOW - 5}]


def test_hard_cap_expiry_ordering_and_malformed_rows(monkeypatch):
    monkeypatch.setattr(history, "MAX_EVENTS", 4)
    history.mode("sleep", "boot", ts=NOW - history.RETENTION_S - 1)
    history.wake("noise", ts=NOW - 9)
    history.wake("wave", ts=NOW - 4)
    history.wake("noise", ts=NOW - 5)  # wall clock stepped back
    with history.path().open("a", encoding="utf-8") as file:
        file.write('bad json\n{"kind":"mode","ts":"unknown","to":"made-up"}\n')
    history.wake("wake_word", model="okay_nabu", score=0.75, ts=NOW - 3)
    history.wake("noise", ts=NOW - 1)
    rows = history.read(now=NOW, since_s=100)["events"]
    assert [r["ts"] for r in rows] == [NOW - 5, NOW - 4, NOW - 3, NOW - 1]
    assert len(history.path().read_text().splitlines()) == 4
    assert all(json.loads(row)["kind"] == "wake" for row in history.path().read_text().splitlines())


def test_future_and_private_fields_are_not_returned():
    history.wake("wake_word", model="/private/file", score=float("nan"), ts=NOW)
    history.wake("wave", ts=NOW + 3600)
    assert history.read(now=NOW, since_s=100)["events"] == [
        {"kind": "wake", "source": "wake_word", "ts": NOW},
    ]


def test_very_old_event_cannot_extend_retention():
    assert not history.mode("sleep", "boot", ts=NOW - history.RETENTION_S - 1)
    assert not history.path().exists()
