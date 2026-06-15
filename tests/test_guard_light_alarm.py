"""Unit tests for the M98 guard intruder light alarm (HA fully mocked).

NEVER touches a real Home Assistant: every test injects a fake ha_client that
records the service calls, and the strobe clock + sleeper are injected so the
loop runs instantly and deterministically with no real timing. Covers:

  * capability classification (color / dim / onoff from supported_color_modes);
  * enumerate skips unavailable + non-light entities and captures prior state;
  * capture -> strobe -> restore sequence (red/blue on color, brightness pulse
    on dim, on/off STAYS ON, all-on-first phase, restore incl. off-stays-off);
  * concurrent dispatch (all per-tick calls submitted to the executor);
  * bounded by max-duration AND flip interval (injected clock, no real sleeps);
  * flag-off => no alarm (no HA calls);
  * debounce (one alarm per detection burst, via the patrol controller);
  * failure-isolated (an HA error is swallowed; the patrol is unaffected);
  * detection hook fires the alarm ONLY when flag on + guard engaged + person
    detected, and the existing alert announce + expression still fire.
"""

from __future__ import annotations

import concurrent.futures
from dataclasses import dataclass

import pytest

from reachy_subconscious_expression_app.guard import light_alarm as la
from reachy_subconscious_expression_app.guard.patrol import PatrolController


# ---- fakes ----------------------------------------------------------------


class FakeHA:
    """A fake ha_client: records every service call; scriptable states + faults.

    NEVER hits a real HA — it just appends calls to ``self.calls`` so tests can
    assert the strobe/restore sequence. ``states`` is the /api/states payload
    returned by ``get_states``. Set ``states_fault`` / ``call_fault`` to make
    the respective method raise, exercising failure-isolation.
    """

    def __init__(self, states=None, *, states_ok=True,
                 states_fault=False, call_fault=False):
        self.states = states or []
        self.states_ok = states_ok
        self.states_fault = states_fault
        self.call_fault = call_fault
        self.calls: list[tuple[str, str, dict]] = []
        self.get_states_count = 0

    def get_states(self, *, timeout_s=6.0):
        self.get_states_count += 1
        if self.states_fault:
            raise RuntimeError("boom: states")
        if not self.states_ok:
            return {"ok": False, "error": "HA_URL env var is not set"}
        return {"ok": True, "data": self.states}

    def call_service(self, domain, service, data=None, *, timeout_s=6.0):
        self.calls.append((domain, service, dict(data or {})))
        if self.call_fault:
            raise RuntimeError("boom: call")
        return {"ok": True, "data": []}


class FakeClock:
    """Monotonic clock that advances by ``flip`` on each injected sleep.

    Lets the strobe run a fixed number of flips before the duration cap trips,
    with NO real time spent. ``now()`` returns the accumulated time; ``sleep``
    advances it (mirroring real wall-clock progressing across flips).
    """

    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, secs):
        self.t += secs


def states_payload():
    """A realistic /api/states mix: 1 color, 1 dim, 1 onoff, 1 unavailable,
    plus a non-light entity that must be ignored."""
    return [
        {"entity_id": "light.colour_lamp", "state": "on",
         "attributes": {"supported_color_modes": ["rgb"],
                        "brightness": 200, "rgb_color": [10, 20, 30]}},
        {"entity_id": "light.dimmer", "state": "off",
         "attributes": {"supported_color_modes": ["brightness"],
                        "brightness": 80}},
        {"entity_id": "light.porch", "state": "on",
         "attributes": {"supported_color_modes": ["onoff"]}},
        {"entity_id": "light.broken", "state": "unavailable",
         "attributes": {"supported_color_modes": ["rgb"]}},
        {"entity_id": "switch.kettle", "state": "on", "attributes": {}},
    ]


def run_one_alarm(ha, *, flips_before_cap=3, **kw):
    """Drive run_alarm with the fake HA + a clock capped after ``flips_before_cap``
    flips. Uses a real (tiny) ThreadPoolExecutor so concurrent dispatch is
    genuinely exercised but deterministically joined before each return."""
    clk = FakeClock()
    flip = 1.0
    cap = flip * flips_before_cap  # clock advances `flip` per sleep
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        summary = la.run_alarm(
            get_states=ha.get_states,
            call_service=ha.call_service,
            clock=clk.now,
            sleep=clk.sleep,
            executor=ex,
            flip_s=flip,
            max_s=cap,
            **kw,
        )
    return summary


# ---- capability classification -------------------------------------------


@pytest.mark.parametrize("attrs,expect", [
    ({"supported_color_modes": ["rgb"]}, la.CAP_COLOR),
    ({"supported_color_modes": ["hs"]}, la.CAP_COLOR),
    ({"supported_color_modes": ["xy"]}, la.CAP_COLOR),
    ({"supported_color_modes": ["rgbw"]}, la.CAP_COLOR),
    ({"supported_color_modes": ["rgbww"]}, la.CAP_COLOR),
    ({"supported_color_modes": ["color_temp", "rgb"]}, la.CAP_COLOR),  # intersects
    ({"supported_color_modes": ["brightness"]}, la.CAP_DIM),
    ({"supported_color_modes": ["color_temp"], "brightness": 5}, la.CAP_DIM),
    ({"supported_color_modes": ["onoff"]}, la.CAP_ONOFF),
    ({"supported_color_modes": []}, la.CAP_ONOFF),
    ({}, la.CAP_ONOFF),
    (None, la.CAP_ONOFF),
])
def test_classify_capability(attrs, expect):
    assert la.classify_capability(attrs) == expect


def test_classify_handles_uppercase_modes():
    assert la.classify_capability({"supported_color_modes": ["RGB"]}) == la.CAP_COLOR


# ---- enumerate ------------------------------------------------------------


def test_enumerate_filters_and_captures_prior_state():
    lights = la.enumerate_lights(states_payload())
    ids = [li.entity_id for li in lights]
    # switch.* dropped, light.broken (unavailable) dropped.
    assert ids == ["light.colour_lamp", "light.dimmer", "light.porch"]

    colour, dim, onoff = lights
    assert colour.capability == la.CAP_COLOR
    assert colour.was_on is True
    assert colour.brightness == 200
    assert colour.rgb_color == [10, 20, 30]

    assert dim.capability == la.CAP_DIM
    assert dim.was_on is False
    assert dim.brightness == 80

    assert onoff.capability == la.CAP_ONOFF
    assert onoff.was_on is True
    assert onoff.brightness is None
    assert onoff.rgb_color is None


def test_enumerate_empty_states():
    assert la.enumerate_lights([]) == []
    assert la.enumerate_lights(None) == []


# ---- strobe / restore payloads -------------------------------------------


def test_strobe_payload_color_alternates_red_blue():
    li = la.LightState("light.x", la.CAP_COLOR, True, 200, [1, 2, 3])
    svc0, d0 = la._strobe_payload(li, 0)
    svc1, d1 = la._strobe_payload(li, 1)
    assert svc0 == "turn_on" and d0["rgb_color"] == [255, 0, 0]
    assert d0["brightness_pct"] == 100
    assert svc1 == "turn_on" and d1["rgb_color"] == [0, 0, 255]


def test_strobe_payload_dim_pulses_brightness():
    li = la.LightState("light.x", la.CAP_DIM, True, 80, None)
    _, d0 = la._strobe_payload(li, 0)
    _, d1 = la._strobe_payload(li, 1)
    assert d0["brightness_pct"] == 100
    assert d1["brightness_pct"] == 12
    assert "rgb_color" not in d0


def test_strobe_payload_onoff_stays_on_both_phases():
    # user 2026-06-15: on/off lights stay ON the whole alarm (whole house
    # lit) — only colour/dim lights animate; never flash dark mid-alarm.
    li = la.LightState("light.x", la.CAP_ONOFF, True, None, None)
    svc0, d0 = la._strobe_payload(li, 0)
    svc1, d1 = la._strobe_payload(li, 1)
    assert svc0 == "turn_on" and svc1 == "turn_on"
    assert d0 == d1 == {"entity_id": "light.x"}


def test_all_on_payload_lights_everything_full():
    color = la.LightState("light.c", la.CAP_COLOR, False, None, None)
    dim = la.LightState("light.d", la.CAP_DIM, False, None, None)
    onoff = la.LightState("light.o", la.CAP_ONOFF, False, None, None)
    sc, dc = la._all_on_payload(color)
    assert sc == "turn_on" and dc["brightness_pct"] == 100 and dc["rgb_color"] == [255, 255, 255]
    sd, dd = la._all_on_payload(dim)
    assert sd == "turn_on" and dd["brightness_pct"] == 100
    so, do = la._all_on_payload(onoff)
    assert so == "turn_on" and do == {"entity_id": "light.o"}


def test_restore_payload_off_stays_off():
    li = la.LightState("light.x", la.CAP_COLOR, False, 200, [1, 2, 3])
    svc, d = la._restore_payload(li)
    assert svc == "turn_off"
    assert d == {"entity_id": "light.x"}


def test_restore_payload_on_carries_captured_state():
    li = la.LightState("light.x", la.CAP_COLOR, True, 200, [10, 20, 30])
    svc, d = la._restore_payload(li)
    assert svc == "turn_on"
    assert d["rgb_color"] == [10, 20, 30]
    assert d["brightness"] == 200


# ---- full run: capture -> strobe -> restore -------------------------------


def test_run_alarm_strobes_then_restores():
    ha = FakeHA(states_payload())
    summary = run_one_alarm(ha, flips_before_cap=2)

    assert summary["lights"] == 3
    assert summary["flips"] == 2
    assert summary["restored"] == 3

    # Call order: 3 all-on (whole house lit first), then 6 strobe
    # (2 flips * 3 lights), then 3 restore.
    all_on_calls = ha.calls[:3]
    strobe_calls = ha.calls[3:-3]
    restore_calls = ha.calls[-3:]

    # all-on-first: every light turned on.
    assert len(all_on_calls) == 3
    assert all(c[1] == "turn_on" for c in all_on_calls)

    # 2 flips * 3 lights = 6 strobe calls.
    assert len(strobe_calls) == 6

    # Colour light: red on phase 0, blue on phase 1.
    colour = [c for c in strobe_calls if c[2].get("entity_id") == "light.colour_lamp"]
    assert colour[0][2]["rgb_color"] == [255, 0, 0]
    assert colour[1][2]["rgb_color"] == [0, 0, 255]

    # Dim light: brightness pulse 100 -> 12.
    dim = [c for c in strobe_calls if c[2].get("entity_id") == "light.dimmer"]
    assert dim[0][2]["brightness_pct"] == 100
    assert dim[1][2]["brightness_pct"] == 12

    # On/off light: stays ON both phases (never flashed dark mid-alarm).
    onoff = [c for c in strobe_calls if c[2].get("entity_id") == "light.porch"]
    assert onoff[0][1] == "turn_on"
    assert onoff[1][1] == "turn_on"

    # Restore: colour back on with captured rgb+brightness; dim was OFF so it
    # stays off; porch was on so back on.
    by_id = {c[2]["entity_id"]: c for c in restore_calls}
    assert by_id["light.colour_lamp"][1] == "turn_on"
    assert by_id["light.colour_lamp"][2]["rgb_color"] == [10, 20, 30]
    assert by_id["light.colour_lamp"][2]["brightness"] == 200
    assert by_id["light.dimmer"][1] == "turn_off"   # off stays off
    assert by_id["light.porch"][1] == "turn_on"


def test_run_alarm_no_lights_does_nothing_but_no_crash():
    ha = FakeHA([{"entity_id": "switch.x", "state": "on", "attributes": {}}])
    summary = run_one_alarm(ha)
    assert summary["lights"] == 0
    assert summary["flips"] == 0
    assert ha.calls == []


# ---- concurrency ----------------------------------------------------------


class RecordingExecutor:
    """A drop-in Executor that records submissions then runs them inline.

    Lets a test assert that ALL per-tick calls were dispatched together (one
    submit per light per flip) rather than serially issued — the strobe must be
    synchronised, not a slow ripple."""

    def __init__(self):
        self.submitted = 0

    def submit(self, fn, *args, **kw):
        self.submitted += 1
        fut: concurrent.futures.Future = concurrent.futures.Future()
        try:
            fut.set_result(fn(*args, **kw))
        except Exception as e:  # pragma: no cover - defensive
            fut.set_exception(e)
        return fut

    def shutdown(self, wait=True):
        pass


def test_concurrent_dispatch_submits_all_calls_to_executor():
    ha = FakeHA(states_payload())
    ex = RecordingExecutor()
    clk = FakeClock()
    summary = la.run_alarm(
        get_states=ha.get_states, call_service=ha.call_service,
        clock=clk.now, sleep=clk.sleep, executor=ex,
        flip_s=1.0, max_s=2.0,
    )
    # 3 all-on + 2 flips*3 lights (strobe) + 3 (restore) = 12 submissions.
    assert ex.submitted == 12
    assert summary["flips"] == 2


# ---- bounded by duration + flip interval ----------------------------------


def test_bounded_by_max_duration():
    ha = FakeHA(states_payload())
    clk = FakeClock()
    # flip 1.0, cap 5.0 -> clock advances 1.0 per sleep, so 5 flips then stop.
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        summary = la.run_alarm(
            get_states=ha.get_states, call_service=ha.call_service,
            clock=clk.now, sleep=clk.sleep, executor=ex,
            flip_s=1.0, max_s=5.0,
        )
    assert summary["flips"] == 5


def test_bounded_by_should_continue_gate():
    ha = FakeHA(states_payload())
    clk = FakeClock()
    # Gate goes False after 2 flips even though the duration cap is huge.
    state = {"flips": 0}

    def cont():
        return state["flips"] < 2

    def sleep(secs):
        clk.sleep(secs)
        state["flips"] += 1

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        summary = la.run_alarm(
            get_states=ha.get_states, call_service=ha.call_service,
            should_continue=cont, clock=clk.now, sleep=sleep, executor=ex,
            flip_s=1.0, max_s=9999.0,
        )
    # 2 flips happen, then cont() is False -> stop (but restore still runs).
    assert summary["flips"] == 2
    assert summary["restored"] == 3


def test_no_sleep_after_final_flip():
    """The flip interval is only paid BETWEEN flips, not after the last one
    (so a stop trips promptly). With cap == 1 flip, exactly one strobe batch
    fires and the loop exits without an extra sleep."""
    ha = FakeHA(states_payload())
    clk = FakeClock()
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        summary = la.run_alarm(
            get_states=ha.get_states, call_service=ha.call_service,
            clock=clk.now, sleep=clk.sleep, executor=ex,
            flip_s=1.0, max_s=1.0,
        )
    assert summary["flips"] == 1


# ---- failure isolation ----------------------------------------------------


def test_get_states_fault_is_swallowed():
    ha = FakeHA(states_fault=True)
    summary = run_one_alarm(ha)
    assert summary == {"lights": 0, "flips": 0, "restored": 0}
    assert ha.calls == []  # never reached service calls


def test_get_states_not_ok_is_swallowed():
    ha = FakeHA(states_ok=False)
    summary = run_one_alarm(ha)
    assert summary["lights"] == 0
    assert ha.calls == []


def test_call_service_fault_does_not_crash_and_still_restores():
    # Every service call raises; the alarm must swallow each and STILL attempt
    # the full strobe + restore (best-effort per light).
    ha = FakeHA(states_payload(), call_fault=True)
    summary = run_one_alarm(ha, flips_before_cap=2)
    assert summary["lights"] == 3
    assert summary["flips"] == 2
    # restore batch was still issued despite every call raising.
    assert summary["restored"] == 3
    # 3 all-on + 6 strobe + 3 restore calls were all attempted.
    assert len(ha.calls) == 12


# ---- flag gate ------------------------------------------------------------


def test_enabled_default_off(monkeypatch):
    monkeypatch.delenv("REACHY_GUARD_LIGHT_ALARM", raising=False)
    assert la.enabled() is False


@pytest.mark.parametrize("val", ["1", "true", "TRUE", "yes", "on", "On"])
def test_enabled_truthy(monkeypatch, val):
    monkeypatch.setenv("REACHY_GUARD_LIGHT_ALARM", val)
    assert la.enabled() is True


@pytest.mark.parametrize("val", ["0", "false", "no", "off", "", "maybe"])
def test_enabled_falsy(monkeypatch, val):
    monkeypatch.setenv("REACHY_GUARD_LIGHT_ALARM", val)
    assert la.enabled() is False


def test_trigger_alarm_flag_off_no_thread_no_calls(monkeypatch):
    monkeypatch.delenv("REACHY_GUARD_LIGHT_ALARM", raising=False)
    ha = FakeHA(states_payload())
    t = la.trigger_alarm(get_states=ha.get_states, call_service=ha.call_service)
    assert t is None
    assert ha.get_states_count == 0
    assert ha.calls == []


def test_trigger_alarm_flag_on_spawns_thread_and_runs(monkeypatch):
    monkeypatch.setenv("REACHY_GUARD_LIGHT_ALARM", "1")
    monkeypatch.setenv("REACHY_GUARD_ALARM_FLIP_S", "0.001")
    monkeypatch.setenv("REACHY_GUARD_ALARM_MAX_S", "0.002")
    ha = FakeHA(states_payload())
    t = la.trigger_alarm(get_states=ha.get_states, call_service=ha.call_service)
    assert t is not None
    t.join(timeout=5.0)
    assert not t.is_alive()
    assert ha.get_states_count == 1
    # at least one strobe flip + a restore batch happened.
    assert any(c[1] in ("turn_on", "turn_off") for c in ha.calls)


def test_env_flip_and_max_overrides(monkeypatch):
    monkeypatch.setenv("REACHY_GUARD_ALARM_FLIP_S", "0.5")
    monkeypatch.setenv("REACHY_GUARD_ALARM_MAX_S", "12.0")
    assert la._flip_s() == 0.5
    assert la._max_s() == 12.0


def test_env_bad_values_fall_back(monkeypatch):
    monkeypatch.setenv("REACHY_GUARD_ALARM_FLIP_S", "notanum")
    monkeypatch.setenv("REACHY_GUARD_ALARM_MAX_S", "-3")
    assert la._flip_s() == la.FLIP_S_DEFAULT
    assert la._max_s() == la.MAX_S_DEFAULT


# ---- patrol detection-hook integration ------------------------------------


@dataclass
class FakeDetection:
    label: str
    confidence: float


class HookRecorder:
    """Minimal injected sinks for a PatrolController, recording the lock-on
    side effects so we can assert the alarm fires alongside announce + emotion,
    and exactly once per detection burst."""

    def __init__(self, frames):
        self.frames = list(frames)
        self._i = 0
        self.announces: list[str] = []
        self.emotions: list[str] = []
        self.tracks: list = []
        self.alarm_fires = 0
        self._t = 0.0

    def pan_to(self, yaw, head, dur):
        pass

    def capture_frame(self):
        return object()

    def detect(self, frame):
        i = self._i
        self._i += 1
        return self.frames[i] if i < len(self.frames) else []

    def announce(self, text):
        self.announces.append(text)

    def track(self, det):
        self.tracks.append(det)

    def play_primitive(self, name):
        pass

    def play_emotion(self, name):
        self.emotions.append(name)

    def trigger_light_alarm(self):
        self.alarm_fires += 1

    def sleep(self, secs):
        self._t += secs

    def now(self):
        return self._t


def make_controller(frames, **kw):
    rec = HookRecorder(frames)
    kw.setdefault("choose", lambda seq: seq[0])
    ctrl = PatrolController(
        pan_to=rec.pan_to, capture_frame=rec.capture_frame, detect=rec.detect,
        announce=rec.announce, track=rec.track, play_primitive=rec.play_primitive,
        play_emotion=rec.play_emotion, sleep=rec.sleep, now=rec.now,
        track_lost_k=99,  # stay in tracking across the burst
        **kw,
    )
    return ctrl, rec


def test_detection_fires_alarm_alongside_alert_and_expression():
    det = FakeDetection("person", 0.9)
    ctrl, rec = make_controller(
        [[det]], trigger_light_alarm=lambda: rec.trigger_light_alarm())
    ctrl.step()  # sweep step -> detection -> lock-on
    # The EXISTING alert + expression still fire...
    assert len(rec.announces) == 1
    assert len(rec.emotions) == 1
    assert rec.tracks == [det]
    # ...AND the light alarm fired.
    assert rec.alarm_fires == 1


def test_alarm_debounced_one_per_detection_burst():
    det = FakeDetection("person", 0.9)
    # Detected on the first sweep frame, then present for several more tracking
    # frames (same person in view) — the alarm must fire ONCE.
    frames = [[det], [det], [det], [det]]
    ctrl, rec = make_controller(
        frames, trigger_light_alarm=lambda: rec.trigger_light_alarm())
    for _ in range(len(frames)):
        ctrl.step()
    assert rec.alarm_fires == 1  # one alarm for the whole burst
    assert len(rec.tracks) == 4   # but tracking kept following every frame


def test_no_alarm_sink_means_no_alarm_and_unchanged_behaviour():
    det = FakeDetection("person", 0.9)
    # trigger_light_alarm left as None (the default + flag-off case).
    ctrl, rec = make_controller([[det]])
    ctrl.step()
    assert rec.alarm_fires == 0
    # alert + expression + track all still happen exactly as before.
    assert len(rec.announces) == 1
    assert len(rec.emotions) == 1
    assert rec.tracks == [det]


def test_alarm_trigger_failure_does_not_wedge_patrol():
    det = FakeDetection("person", 0.9)

    def boom():
        raise RuntimeError("HA exploded")

    ctrl, rec = make_controller([[det]], trigger_light_alarm=boom)
    # Must NOT raise — the failure is swallowed and the lock-on completes.
    ctrl.step()
    assert len(rec.announces) == 1
    assert len(rec.emotions) == 1
    assert rec.tracks == [det]
    assert ctrl.tracking is True
