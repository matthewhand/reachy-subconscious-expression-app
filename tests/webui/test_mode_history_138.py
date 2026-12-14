"""Read-only Glance history through real guardian, scheduler and browser seams."""
from datetime import datetime
from pathlib import Path
import time

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.audio import night_volume
from reachy_subconscious_expression_app.core import live_contracts, mode_history
from reachy_subconscious_expression_app.subconscious.state_machine import State
from reachy_subconscious_expression_app.webui import server
from tests.unit.guardian.test_sleep_lock import _guardian, _join_fade, env  # noqa: F401
from tests.webui.test_workspace_ui_68 import (
    SHOTS, VIEWPORTS, _inside, _no_overflow, base_url, browser, mk,  # noqa: F401
)


def _events():
    return mode_history.read()["events"]


def test_guardian_sleep_statue_chat_and_wake_events_use_real_triggers(env, monkeypatch):
    g, hook = _guardian(env)
    monkeypatch.setattr(g, "WAVE_HELLO_TIMEOUT_S", 0)
    monkeypatch.setattr(g, "_wave_spoken_hello", lambda *args, **kwargs: None)
    monkeypatch.setattr(g, "_apply_statue_peek", lambda: True)
    monkeypatch.setattr(g, "_ensure_torque_off", lambda *args, **kwargs: None)
    monkeypatch.setattr(g, "_ensure_motors_energized", lambda *args, **kwargs: True)
    monkeypatch.setattr(g, "_handle_expressive_chat_wake", lambda *args: None)
    monkeypatch.setattr(g, "_begin_voice_release", lambda *args: None)
    monkeypatch.setattr(g, "_wake_router", type("Route", (), {"route": lambda *_: None})())

    g._enter_statue("webui")
    g._record_statue_torque(True)
    g._record_statue_torque(True)
    g._wave_start_chat_locked()
    assert hook.is_active()
    g.sleep("schedule:window-start")
    _join_fade(g)
    assert g.state.current == State.SLEEPING
    g._on_wake_event("okay_nabu", 0.9)
    g._sleep_unlock("webui")
    assert g.noise_to_statue("noise")
    rows = _events()
    assert [(row["to"], row["reason"]) for row in rows if row["kind"] == "mode"] == [
        ("statue", "webui"), ("statue_rest", "motor_rest"), ("chat", "wave"),
        ("sleep", "schedule"), ("statue_rest", "noise"),
    ]
    assert [row["source"] for row in rows if row["kind"] == "wake"] == [
        "wave", "wake_word", "noise",
    ]
    wake_word = next(row for row in rows if row.get("source") == "wake_word")
    assert (wake_word["model"], wake_word["score"]) == ("okay_nabu", 0.9)
    assert [row["active"] for row in rows if row["kind"] == "quiet"] == [True, False]


def test_manual_statue_rest_does_not_claim_a_noise_detection(env, monkeypatch):
    g, _ = _guardian(env, state=State.SLEEPING)
    monkeypatch.setattr(g, "_apply_statue_peek", lambda: True)
    monkeypatch.setattr(g, "_ensure_torque_off", lambda *args, **kwargs: None)
    assert g.request_statue_rest("request") == (True, "ok")
    assert [(row["kind"], row["to"], row["reason"]) for row in _events()] == [
        ("mode", "statue_rest", "webui"),
    ]


def test_failed_night_volume_write_does_not_record_a_cap(env, monkeypatch):
    monkeypatch.setattr(night_volume, "_robot_sleeping", lambda: False)
    night_volume.set_config(enabled=True, start="20:00", end="09:00", volume_pct=22)
    class Volume:
        result = False

        def current_percent(self):
            return 51

        def set_percent(self, pct):
            return self.result

    volume = Volume()
    scheduler = night_volume.NightVolumeScheduler(volume)
    monkeypatch.setattr(scheduler, "_sfx_master_muted", lambda: False)
    monkeypatch.setattr(scheduler, "_maybe_request_sleep", lambda state: None)
    night = datetime(2026, 11, 12, 23)
    day = datetime(2026, 11, 13, 12)
    assert scheduler.tick(night) == "dim-failed"
    assert _events() == []
    volume.result = True
    assert scheduler.tick(night) == "dimmed"
    assert scheduler.tick(day) == "restored"
    assert [(row["active"], row.get("volume_pct")) for row in _events()] == [
        (True, 22), (False, None),
    ]


def test_mode_history_is_family_only_with_bounded_window_and_server_config(env, monkeypatch):
    monkeypatch.setenv("REACHY_AUTH_MODE", "enforce")
    monkeypatch.setenv("REACHY_TOKEN", "family-test-138")
    client = TestClient(server.app, client=("192.0.2.5", 1234))
    headers = {"Authorization": "Bearer family-test-138"}
    assert client.get("/events/modes").status_code == 401
    assert client.get("/events/modes?since_s=86401", headers=headers).status_code == 422
    assert client.get("/events/modes?limit=2049", headers=headers).status_code == 422
    now = time.time()
    mode_history.mode("sleep", "schedule", ts=now - 300)
    mode_history.wake("wave", ts=now - 40)
    mode_history.wake("noise", ts=now - 25)
    night_volume.set_config(enabled=True, start="20:00", end="09:00", volume_pct=21)
    response = client.get("/events/modes?since_s=60&limit=1", headers=headers)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    payload = response.json()
    assert payload["truncated"] is True
    assert [row["source"] for row in payload["events"]] == ["noise"]
    assert [row["to"] for row in payload["anchors"]] == ["sleep"]
    assert payload["schedule"] == {"enabled": True, "start": "20:00", "end": "09:00", "volume_pct": 21}


@pytest.mark.parametrize("name,w,h,theme", [
    ("s10e", 320, 537, "dark"),
    *((n, w, h, "dark") for n, w, h, _ in VIEWPORTS),
    ("phone390", 390, 844, "light"),
])
def test_glance_history_synthetic_viewports(mk, monkeypatch, name, w, h, theme, tmp_path):
    monkeypatch.setattr(night_volume, "STATE_FILE", tmp_path / "night-volume.json")
    night_volume.set_config(enabled=True, start="20:00", end="09:00", volume_pct=21)
    now = time.time()
    mode_history.mode("sleep", "boot", ts=now - 50000)
    mode_history.policy("quiet", True, ts=now - 45000)
    mode_history.policy("cap", True, volume_pct=21, ts=now - 44000)
    mode_history.wake("wake_word", model="okay_nabu", score=0.9, ts=now - 550)
    mode_history.wake("noise", ts=now - 300)
    mode_history.wake("wave", ts=now - 200)
    mode_history.mode("chat", "wave", ts=now - 190)

    p = mk(w, h, theme)
    p.pg.goto(f"{p.base}/glance?theme={theme}", wait_until="domcontentloaded")
    assert _inside(p, "[data-testid=topbar-terminate-motors]")
    summary = p.pg.get_by_test_id("mode-history").locator("summary")
    assert summary.bounding_box()["height"] >= 44
    with p.pg.expect_request(lambda req: req.url.endswith("/events/modes")) as request:
        summary.click()
    assert request.value.method == "GET"
    p.pg.get_by_text("Scheduled quiet hours 20:00–09:00 · volume cap 21%", exact=True).wait_for()
    assert p.pg.locator("[data-history-chart] svg").count() == 4
    assert p.pg.locator("[data-history-recent] li").count() == 7
    assert _no_overflow(p)
    if SHOTS:
        shots = Path(SHOTS)
        shots.mkdir(parents=True, exist_ok=True)
        p.pg.add_style_tag(content="img,canvas,video{visibility:hidden!important}")
        p.pg.get_by_test_id("mode-history").screenshot(path=shots / f"mode-history-{name}-{theme}.png")
    assert p.posts == []
    assert p.errors == []


def test_guard_history_records_entry_and_exit_after_confirmation(env, monkeypatch):
    g, _ = _guardian(env)
    for name in ("ensure_guard_alert_cache", "_prepare_vision_budget", "_enqueue_announce_desire",
                 "_ensure_motors_energized", "_enqueue_wake_ack_flick", "_start_guard_patrol"):
        monkeypatch.setattr(g, name, lambda *args, **kwargs: None)
    monkeypatch.setattr(g, "_stop_guard_patrol", lambda: True)
    g._enter_statue("boot")
    g._enter_guard_mode("webui")
    g._exit_guard_mode("webui")
    assert [(row["to"], row["reason"]) for row in _events() if row["kind"] == "mode"] == [
        ("statue", "boot"), ("guard", "webui"), ("active", "webui"),
    ]


def test_simulated_wake_is_not_shown_as_a_physical_detection(env, monkeypatch):
    g, _ = _guardian(env)
    monkeypatch.setattr(g, "_handle_expressive_chat_wake", lambda *args: None)
    monkeypatch.setattr(g, "_wake_router", type("Route", (), {"route": lambda *_: None})())
    g._handle_request_verb(live_contracts.VERB_SIMULATE_WAKE, arg="okay_nabu")
    assert not _events()
    assert live_contracts.read_wake_events()[0]["model"] == "okay_nabu"
