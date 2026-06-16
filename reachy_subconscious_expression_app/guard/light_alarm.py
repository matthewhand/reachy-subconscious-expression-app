"""M98 — guard intruder light alarm: strobe the whole house on person-detect.

When guard mode's patrol locks onto a person/body (the M86 detection-response,
alongside the existing alert announce + expression), this module strobes every
available Home Assistant light red/blue (or pulses brightness / flashes on-off,
per each light's capability), then RESTORES every light to its prior state.

Design (the live-validated approach — the steward ran exactly this against the
real HA tonight, 14 lights, restored cleanly):

  * ENUMERATE — GET /api/states, keep ``entity_id`` startswith ``light.`` and
    ``state != "unavailable"``.
  * CAPABILITY (per light, from ``attributes.supported_color_modes``):
      COLOR  if it intersects {hs, rgb, rgbw, rgbww, xy}
      DIM    else if 'brightness' in modes OR attributes.brightness is not None
      ONOFF  otherwise
  * CAPTURE prior state FIRST — on/off, brightness, rgb_color.
  * STROBE (alternate phase each tick), all per-tick calls fired CONCURRENTLY
    via a thread pool so the strobe is synchronised, not a slow ripple:
      COLOR  -> light.turn_on rgb_color [255,0,0]/[0,0,255], brightness_pct 100
      DIM    -> light.turn_on brightness_pct 100/12
      ONOFF  -> light.turn_on / light.turn_off
  * BOUNDED — flip every ``REACHY_GUARD_ALARM_FLIP_S`` (default 0.7s) for at
    most ``REACHY_GUARD_ALARM_MAX_S`` (default 30s), OR until the injected
    ``should_continue`` predicate goes False (guard disengaged / detection
    cleared) — whichever first.
  * RESTORE (always, in a ``finally``) — each light: if it was off, turn_off;
    else turn_on with its captured rgb_color + brightness.

SAFETY / ISOLATION:
  * Flag-gated DEFAULT OFF (``REACHY_GUARD_LIGHT_ALARM``); ships DARK.
  * HA access is DIRECT REST via :mod:`..ha_client` (NOT the MCP bridge) for
    low-latency fire-and-forget — a ~1.4 Hz strobe can't tolerate stdio MCP.
  * Best-effort + failure-isolated: any HA error (light offline, REST timeout,
    no HA creds) is swallowed + logged and NEVER wedges the patrol or blocks
    the existing alert/expression. :func:`trigger_alarm` runs the whole thing on
    a DAEMON thread so the patrol loop continues immediately.
  * Everything is INJECTABLE (states getter, service caller, clock, sleeper,
    executor) so it is unit-tested with a fake ha_client and never touches a
    real HA.
"""

from __future__ import annotations

import concurrent.futures
import logging
import os
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional, Sequence

log = logging.getLogger("guard.light_alarm")

# ---- capability classification --------------------------------------------

# Colour modes that mean "this light can do an RGB colour" (HA's
# light.LightEntityFeature colour modes). If the light advertises any of these
# it gets the red/blue strobe.
COLOR_MODES: frozenset[str] = frozenset({"hs", "rgb", "rgbw", "rgbww", "xy"})

CAP_COLOR = "color"
CAP_DIM = "dim"
CAP_ONOFF = "onoff"

# Strobe colours / brightness for each capability tier.
STROBE_RGB_A: list[int] = [255, 0, 0]   # red
STROBE_RGB_B: list[int] = [0, 0, 255]   # blue
STROBE_DIM_HI: int = 100                # brightness_pct, phase A
STROBE_DIM_LO: int = 12                 # brightness_pct, phase B

# ---- bounds (env-tunable) -------------------------------------------------

FLIP_S_DEFAULT: float = 0.7             # seconds per strobe flip (~1.4 Hz)
MAX_S_DEFAULT: float = 30.0             # hard cap on total strobe duration
# Cap the concurrent per-tick HA calls; the live demo used a thread pool of
# ~16. Bounded so a huge light count can't spawn an unbounded pool.
MAX_WORKERS: int = 16
# Short per-call REST timeout — a slow/offline light must not stall a flip.
SERVICE_TIMEOUT_S: float = 2.0


def enabled() -> bool:
    """Whether the M98 light alarm is ON. DEFAULT OFF — ships dark.

    Read fresh from ``REACHY_GUARD_LIGHT_ALARM`` at call time (house pattern,
    cf. the guard cadence / M19 wake greeting reads) so an operator can flip it
    live without a restart. Anything but an explicit truthy value keeps the
    alarm dark.
    """
    return os.environ.get(
        "REACHY_GUARD_LIGHT_ALARM", "").strip().lower() in (
        "1", "true", "yes", "on")


def _flip_s() -> float:
    """Seconds per strobe flip, read fresh from env; default on bad value."""
    try:
        v = float(os.environ.get("REACHY_GUARD_ALARM_FLIP_S", FLIP_S_DEFAULT))
        return v if v > 0 else FLIP_S_DEFAULT
    except (TypeError, ValueError):
        return FLIP_S_DEFAULT


def _max_s() -> float:
    """Hard cap on total strobe duration (seconds), read fresh from env."""
    try:
        v = float(os.environ.get("REACHY_GUARD_ALARM_MAX_S", MAX_S_DEFAULT))
        return v if v > 0 else MAX_S_DEFAULT
    except (TypeError, ValueError):
        return MAX_S_DEFAULT


def classify_capability(attrs: dict | None) -> str:
    """Classify a light's strobe capability from its attributes.

    COLOR if ``supported_color_modes`` intersects {hs, rgb, rgbw, rgbww, xy};
    else DIM if 'brightness' is a supported mode OR ``attributes.brightness`` is
    set; else ONOFF. Mirrors the live-validated rule exactly.
    """
    attrs = attrs or {}
    modes = attrs.get("supported_color_modes") or []
    try:
        mode_set = {str(m).lower() for m in modes}
    except TypeError:
        mode_set = set()
    if mode_set & COLOR_MODES:
        return CAP_COLOR
    if "brightness" in mode_set or attrs.get("brightness") is not None:
        return CAP_DIM
    return CAP_ONOFF


@dataclass
class LightState:
    """A light enumerated for the alarm + its captured prior state.

    ``capability`` is one of CAP_COLOR / CAP_DIM / CAP_ONOFF. ``was_on`` /
    ``brightness`` / ``rgb_color`` snapshot the state to restore afterwards.
    """

    entity_id: str
    capability: str
    was_on: bool
    brightness: Optional[int]
    rgb_color: Optional[list[int]]


def enumerate_lights(states: Sequence[dict]) -> list[LightState]:
    """Build the alarm's light list from a /api/states payload.

    Keeps every entity whose id starts with ``light.`` and whose state is not
    ``unavailable``, classifying capability and capturing prior on/off,
    brightness and rgb_color for the restore.
    """
    out: list[LightState] = []
    for ent in states or []:
        if not isinstance(ent, dict):
            continue
        eid = ent.get("entity_id") or ""
        if not eid.startswith("light."):
            continue
        state = ent.get("state")
        if state == "unavailable":
            continue
        attrs = ent.get("attributes") or {}
        brightness = attrs.get("brightness")
        rgb = attrs.get("rgb_color")
        out.append(LightState(
            entity_id=eid,
            capability=classify_capability(attrs),
            was_on=(state == "on"),
            brightness=int(brightness) if brightness is not None else None,
            rgb_color=list(rgb) if rgb is not None else None,
        ))
    return out


def _strobe_payload(light: LightState, phase: int) -> tuple[str, dict]:
    """The (service, data) for ONE strobe flip of ``light`` at ``phase``.

    ``phase`` alternates 0/1 each tick. COLOR alternates red/blue at full
    brightness; DIM pulses brightness_pct 100/12; ONOFF flashes turn_on/off.
    Returns the bare service name (``"turn_on"`` / ``"turn_off"``) and its
    payload (entity_id always included).
    """
    eid = light.entity_id
    if light.capability == CAP_COLOR:
        rgb = STROBE_RGB_A if phase == 0 else STROBE_RGB_B
        return "turn_on", {"entity_id": eid, "rgb_color": rgb,
                           "brightness_pct": 100}
    if light.capability == CAP_DIM:
        pct = STROBE_DIM_HI if phase == 0 else STROBE_DIM_LO
        return "turn_on", {"entity_id": eid, "brightness_pct": pct}
    # ONOFF — no colour/brightness to vary, so it STAYS ON for the whole
    # alarm (user 2026-06-15: the whole house stays lit; on/off lights are
    # never flashed dark mid-alarm — only colour/dim lights animate).
    return "turn_on", {"entity_id": eid}


def _all_on_payload(light: LightState) -> tuple[str, dict]:
    """Turn ``light`` fully ON for the pre-strobe phase — the whole house
    lights up FIRST (user 2026-06-15), then the red/blue dance begins.
    COLOR -> white at full brightness; DIM -> 100%; ONOFF -> on."""
    eid = light.entity_id
    if light.capability == CAP_COLOR:
        return "turn_on", {"entity_id": eid, "rgb_color": [255, 255, 255],
                           "brightness_pct": 100}
    if light.capability == CAP_DIM:
        return "turn_on", {"entity_id": eid, "brightness_pct": 100}
    return "turn_on", {"entity_id": eid}


def _restore_payload(light: LightState) -> tuple[str, dict]:
    """The (service, data) to RESTORE ``light`` to its captured prior state.

    Off-stays-off (turn_off); otherwise turn_on carrying the captured
    rgb_color + brightness so colour-temp/brightness aren't clobbered.
    """
    if not light.was_on:
        return "turn_off", {"entity_id": light.entity_id}
    data: dict = {"entity_id": light.entity_id}
    if light.rgb_color is not None:
        data["rgb_color"] = list(light.rgb_color)
    if light.brightness is not None:
        data["brightness"] = light.brightness
    return "turn_on", data


def _dispatch_concurrent(
    calls: Sequence[tuple[str, dict]],
    call_service: Callable[..., dict],
    executor: concurrent.futures.Executor,
    *,
    timeout_s: float = SERVICE_TIMEOUT_S,
) -> None:
    """Fire a batch of ``light.<service>`` calls CONCURRENTLY and wait for all.

    Each call is best-effort: a per-light failure (offline, REST timeout) is
    swallowed + logged so one flaky light never stalls the synchronised flip or
    aborts the rest of the batch. We wait for the whole batch so the next flip
    doesn't overlap the current one.
    """
    futures = []
    for service, data in calls:
        futures.append(executor.submit(
            _safe_call, call_service, service, data, timeout_s))
    for fut in futures:
        try:
            fut.result()
        except Exception:  # noqa: BLE001 — a single light's failure is isolated
            log.debug("light alarm: concurrent call raised (non-fatal)",
                      exc_info=True)


def _safe_call(call_service: Callable[..., dict], service: str, data: dict,
               timeout_s: float) -> None:
    """One isolated ``light.<service>`` call. Never raises."""
    try:
        call_service("light", service, data, timeout_s=timeout_s)
    except Exception:  # noqa: BLE001 — best-effort fire-and-forget
        log.debug("light alarm: %s %s raised (non-fatal)", service,
                  data.get("entity_id"), exc_info=True)


def run_alarm(
    *,
    get_states: Optional[Callable[..., dict]] = None,
    call_service: Optional[Callable[..., dict]] = None,
    should_continue: Optional[Callable[[], bool]] = None,
    clock: Optional[Callable[[], float]] = None,
    sleep: Optional[Callable[[float], None]] = None,
    executor: Optional[concurrent.futures.Executor] = None,
    flip_s: Optional[float] = None,
    max_s: Optional[float] = None,
) -> dict:
    """Run ONE intruder light-alarm: enumerate -> capture -> strobe -> restore.

    Blocking — the caller (:func:`trigger_alarm`) runs it on a daemon thread.
    Fully injectable so tests drive it with a fake ha_client + injected clock
    (no real sleeps, no real HA). Returns a small summary dict (counts) for
    logging/tests; never raises (errors are swallowed + logged).

    Args:
        get_states:     () -> ha_client envelope ``{ok, data:[...states...]}``.
                        Defaults to ``ha_client.get_states``.
        call_service:   (domain, service, data, *, timeout_s) -> envelope.
                        Defaults to ``ha_client.call_service``.
        should_continue: () -> bool, polled before each flip. False ends the
                        strobe early (guard disengaged / detection cleared).
                        Default: always True (run to the duration cap).
        clock / sleep:  injected monotonic clock + sleeper (default
                        ``time.monotonic`` / ``time.sleep``).
        executor:       a thread pool for the concurrent per-tick dispatch.
                        Default: a fresh bounded pool, closed on exit.
        flip_s / max_s: override the env-resolved flip interval + duration cap.
    """
    if get_states is None or call_service is None:
        from ..integrations import ha_client
        get_states = get_states or ha_client.get_states
        call_service = call_service or ha_client.call_service
    clock = clock or time.monotonic
    sleep = sleep or time.sleep
    cont = should_continue or (lambda: True)
    flip = flip_s if flip_s is not None else _flip_s()
    cap_s = max_s if max_s is not None else _max_s()

    summary = {"lights": 0, "flips": 0, "restored": 0}

    # ENUMERATE — best-effort; a creds/REST failure ends the alarm quietly.
    try:
        rsp = get_states()
    except Exception:  # noqa: BLE001
        log.warning("light alarm: get_states raised — alarm skipped",
                    exc_info=True)
        return summary
    if not isinstance(rsp, dict) or not rsp.get("ok"):
        log.warning("light alarm: get_states not ok (%s) — alarm skipped",
                    (rsp or {}).get("error") if isinstance(rsp, dict) else rsp)
        return summary
    data = rsp.get("data")
    lights = enumerate_lights(data if isinstance(data, list) else [])
    summary["lights"] = len(lights)
    if not lights:
        log.info("light alarm: no available lights — nothing to strobe")
        return summary

    log.info("light alarm: strobing %d lights (flip=%.2fs max=%.1fs)",
             len(lights), flip, cap_s)

    owns_executor = executor is None
    if owns_executor:
        executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=min(MAX_WORKERS, max(1, len(lights))),
            thread_name_prefix="guard-light-alarm")
    try:
        # ALL ON FIRST — light the whole house at full, then strobe (user
        # 2026-06-15). One concurrent batch before the loop.
        _dispatch_concurrent([_all_on_payload(li) for li in lights],
                             call_service, executor)
        summary["all_on"] = len(lights)
        # STROBE — alternate phase each flip, bounded by the duration cap, the
        # flip interval, and the should_continue gate.
        start = clock()
        phase = 0
        while cont() and (clock() - start) < cap_s:
            calls = [_strobe_payload(li, phase) for li in lights]
            _dispatch_concurrent(calls, call_service, executor)
            summary["flips"] += 1
            phase ^= 1
            # Re-check the gate / cap before paying the flip interval so we exit
            # promptly when guard disengages mid-strobe.
            if not cont() or (clock() - start) >= cap_s:
                break
            sleep(flip)
    except Exception:  # noqa: BLE001 — the strobe must never crash the thread
        log.warning("light alarm: strobe loop raised (non-fatal)", exc_info=True)
    finally:
        # RESTORE — always, every light back to its captured prior state.
        try:
            restore_calls = [_restore_payload(li) for li in lights]
            _dispatch_concurrent(restore_calls, call_service, executor)
            summary["restored"] = len(restore_calls)
            log.info("light alarm: restored %d lights", len(restore_calls))
        except Exception:  # noqa: BLE001
            log.warning("light alarm: restore raised (non-fatal)", exc_info=True)
        if owns_executor:
            executor.shutdown(wait=True)
    return summary


def trigger_alarm(
    *,
    should_continue: Optional[Callable[[], bool]] = None,
    get_states: Optional[Callable[..., dict]] = None,
    call_service: Optional[Callable[..., dict]] = None,
    thread_name: str = "guard-light-alarm",
) -> Optional[threading.Thread]:
    """Fire the light alarm on a DAEMON thread (the patrol-loop entry point).

    Returns immediately so the patrol's existing alert announce + expression are
    never blocked. Returns the spawned thread (tests can join it) or ``None`` if
    the flag is off / spawn failed — the patrol must continue regardless.

    The thread runs :func:`run_alarm`, which is itself failure-isolated; this
    wrapper additionally guards the thread spawn so even ``Thread.start()``
    raising (resource exhaustion) can't wedge the patrol.
    """
    if not enabled():
        return None
    try:
        t = threading.Thread(
            target=run_alarm,
            kwargs={
                "should_continue": should_continue,
                "get_states": get_states,
                "call_service": call_service,
            },
            name=thread_name,
            daemon=True,
        )
        t.start()
        return t
    except Exception:  # noqa: BLE001 — a failed spawn must not wedge the patrol
        log.warning("light alarm: thread spawn failed (non-fatal)", exc_info=True)
        return None
