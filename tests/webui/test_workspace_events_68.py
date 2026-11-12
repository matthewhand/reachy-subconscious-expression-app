"""Issue #68 — read-only /events feed, /state guardian fields, /workspace route + auth."""

from __future__ import annotations

import json
import time

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.core import live_contracts as lc
from reachy_subconscious_expression_app.webui import events as ev
from reachy_subconscious_expression_app.webui import server

LAN = ("192.0.2.5", 12345)
TOKEN = "fam-token-68"


@pytest.fixture
def feeds(monkeypatch, tmp_path):
    for env, name in (
        ("REACHY_WAKE_EVENT_HISTORY_FILE", "wake.jsonl"),
        ("REACHY_GUARDIAN_STATE_HISTORY_FILE", "gstate.jsonl"),
        ("REACHY_TRANSCRIPT_FILE", "transcript.jsonl"),
        ("REACHY_ACTIVITY_DIARY_FILE", "diary.jsonl"),
        ("REACHY_AMBIENT_NOISE_HISTORY_FILE", "amb.json"),
        ("REACHY_NOTIFICATIONS_FILE", "notify.json"),
        ("REACHY_AUTO_QUIET_HISTORY_FILE", "aq.jsonl"),
    ):
        monkeypatch.setenv(env, str(tmp_path / name))
    return tmp_path


def _jl(path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def test_empty_feeds_never_500(feeds):
    out = ev.build_events()
    assert out["events"] == [] and out["count"] == 0
    assert out["lanes_live"] == {"moves": True, "sense": True, "say": True, "tools": False}


def test_merges_lanes_oldest_first_and_clips(feeds):
    now = time.time()
    _jl(feeds / "wake.jsonl", [{"ts": now - 30, "model": "okay_nabu", "score": 0.9, "state": "SLEEPING"}])
    _jl(feeds / "gstate.jsonl", [{"ts": now - 29, "from": "SLEEPING", "to": "IDLE", "reason": "wake"}])
    _jl(feeds / "diary.jsonl", [{"ts": now - 20, "primitive": "wave_back", "kind": "emotion"},
                                {"ts": now - 10, "primitive": "dance_sway", "kind": "dance"}])
    long = "x" * 200
    lc.append_transcript_event(text=long, role="user", ts=now - 15)
    lc.append_transcript_event(text="Hello there", role="assistant", ts=now - 14)
    lc.append_transcript_event(text="quieter", role="user", announce_text="Sure.", ts=now - 5)
    (feeds / "amb.json").write_text(json.dumps(
        [{"ts": now - 25 + i, "rms": 9, "classification": "loud", "suppressed": False} for i in range(4)]
        + [{"ts": now - 3, "rms": 1, "classification": "quiet", "suppressed": False}]))
    out = ev.build_events(since_s=120, now=now)
    rows = out["events"]
    assert [r["ts"] for r in rows] == sorted(r["ts"] for r in rows)
    by = {}
    for r in rows:
        by.setdefault((r["lane"], r["kind"]), []).append(r)
    assert by[("sense", "wake")][0]["label"] == "okay_nabu"
    assert by[("sense", "state")][0]["label"] == "SLEEPING → IDLE"
    assert {r["label"] for r in by[("moves", "emotion")]} == {"wave_back"}
    assert by[("moves", "dance")][0]["dur"] > by[("moves", "emotion")][0]["dur"]
    assert len(by[("sense", "voice")][0]["label"]) <= ev.LABEL_MAX
    say = {r["label"] for r in by[("say", "say")]}
    assert {"Hello there", "Sure."} <= say          # assistant text + announce text are speech
    assert len(by[("sense", "noise")]) == 1         # 4 loud samples coalesce, quiet ignored
    assert set(r["lane"] for r in rows) <= {"moves", "sense", "say"}


def test_window_and_limit_are_bounded(feeds):
    now = time.time()
    _jl(feeds / "diary.jsonl", [{"ts": now - i, "primitive": f"p{i}", "kind": "emotion"} for i in range(300)])
    out = ev.build_events(since_s=100000, limit=10_000, now=now)
    assert out["since_s"] == ev.MAX_SINCE_S and out["count"] <= ev.MAX_LIMIT
    small = ev.build_events(since_s=60, limit=5, now=now)
    assert small["count"] == 5 and small["events"][-1]["label"] == "p0"


def test_one_broken_source_does_not_take_the_feed_down(feeds, monkeypatch):
    now = time.time()
    _jl(feeds / "diary.jsonl", [{"ts": now - 5, "primitive": "nod", "kind": "emotion"}])
    monkeypatch.setattr(ev, "_transcript_events", lambda s: (_ for _ in ()).throw(RuntimeError("boom")))
    out = ev.build_events(now=now)
    assert [r["label"] for r in out["events"]] == ["nod"]


def test_events_route_shape(feeds):
    c = TestClient(server.app)
    r = c.get("/events", params={"since_s": 30, "limit": 5})
    assert r.status_code == 200
    j = r.json()
    assert set(j) == {"ts_now", "since_s", "count", "lanes_live", "events"}
    assert c.get("/events", params={"since_s": 0}).status_code == 422
    assert c.get("/events", params={"limit": 100000}).status_code == 422


@pytest.mark.parametrize("path", ["/events", "/workspace"])
def test_new_routes_are_family_tier(monkeypatch, path):
    monkeypatch.setenv("REACHY_AUTH_MODE", "enforce")
    monkeypatch.setenv("REACHY_TOKEN", TOKEN)
    c = TestClient(server.app, client=LAN)
    assert c.get(path).status_code == 401
    assert c.get(path, headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 200


def test_workspace_page_is_a_static_shell_with_no_embedded_data():
    c = TestClient(server.app)
    r = c.get("/workspace")
    assert r.status_code == 200
    html = r.text
    assert "/static/workspace.js" in html and "/static/workspace.css" in html
    assert "/home/" not in html and "token" not in html.lower().replace("access token", "")
    # neighbours are untouched
    assert c.get("/glance").status_code == 200
    assert c.get("/lab").status_code == 200


def test_state_guardian_block_carries_lock_and_estop(monkeypatch, tmp_path):
    f = tmp_path / "g.json"
    monkeypatch.setenv("REACHY_GUARDIAN_STATE_FILE", str(f))
    f.write_text(json.dumps({"online": True, "pid": 1, "state": "SLEEPING", "wake_word_armed": True,
                             "guard_mode_engaged": False, "sleep_locked": True, "motor_estop": True,
                             "updated_at": time.time()}))
    g = TestClient(server.app).get("/state").json()["guardian"]
    assert g["state"] == "SLEEPING" and g["sleep_locked"] is True and g["motor_estop"] is True
    assert g["online"] is True and g["guard_mode_engaged"] is False
