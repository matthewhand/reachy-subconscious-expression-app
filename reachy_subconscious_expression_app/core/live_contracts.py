"""Live-ops file-backed contracts (M59).

Tiny cross-process pub/sub between the four moving parts of the live
conversation→expression pipeline, all of which run as **separate
processes**:

    * the conversation app   (bin/conv_motorless.py)      — backend identity
    * the transcript bridge  (bin/transcript_to_motion.py) — heard text + LLM categorisation
    * the guardian/body      (subconscious-body service)   — listening state + e-stop verbs
    * the WebUI              (reachy-subconscious-webui)    — reads all of the above

Like ``subconscious/motor_state.py`` (M36) this is deliberately a set of
small JSON files on ``/tmp`` (tmpfs / RAM-backed on the Pi → zero SD-card
wear, wiped on reboot which is correct for *live* state). Atomic
``os.replace`` makes torn reads impossible; every function is best-effort
and MUST NOT raise into a caller's hot path.

This module is the **interface** the M59 fan-out agents code against:
producers call the ``write_*`` / ``append_*`` helpers; the WebUI calls the
``read_*`` helpers; no producer imports another producer.

Contracts
---------
guardian state   /tmp/reachy-guardian-state.json   {state, wake_word_armed, since_ts, updated_at}
transcript feed  /tmp/reachy-transcript.jsonl       one JSON object per line (bounded, newest kept)
conv backend     /tmp/reachy-conv-backend.json      {backend, display, model, connection_mode, updated_at}
voice path       /tmp/reachy-voice-path.json        {voice_path, reason, updated_at, pid}
conv pidfile     /tmp/reachy-conv.pid               bare PID int (for terminate-conversation)
control channel  /tmp/reachy-guardian-request.txt   one verb per write (shared with the M8 sleep/wake routes)
camera frame     /tmp/reachy-camera-frame.jpg        latest JPEG (Guard mode live view, atomic binary)

M50.3.1 adds two PERSISTENT append-only JSONL ledgers (XDG state dir, NOT
/tmp — they survive a reboot) that the WebUI activations timeline reads:

guardian state hist  ~/.local/state/reachy/guardian-state-history.jsonl  {ts, from, to, reason} per transition
wake event hist      ~/.local/state/reachy/wake-event-history.jsonl      {ts, model, score, state} per wake fire
"""

from __future__ import annotations

import json
import logging
import math
import os
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .ephemeral_paths import default_for, path_for

log = logging.getLogger("live_contracts")

# Advisory lock for read-modify-write JSONL appends.  Uses fcntl.flock (POSIX
# only; always available on the Pi / Linux).  Falls back to a no-op context on
# non-POSIX platforms (tests on macOS/Windows aren't affected).
try:
    import fcntl as _fcntl

    @contextmanager  # type: ignore[misc]
    def _flock_ctx(path: Path):
        """Exclusive advisory lock on `path.with_suffix('.lock')`.

        Protects the read-modify-write window in JSONL append helpers so two
        concurrent writers (e.g. drainer + transcript bridge) don't lose each
        other's event (last-write-wins race).  The lock file is created if
        absent and is never deleted — it outlives the process, which is fine.
        """
        lock_path = path.with_suffix(".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(lock_path, "a") as _lf:
            _fcntl.flock(_lf, _fcntl.LOCK_EX)
            try:
                yield
            finally:
                _fcntl.flock(_lf, _fcntl.LOCK_UN)

except ImportError:  # pragma: no cover — non-POSIX; best-effort

    @contextmanager  # type: ignore[misc]
    def _flock_ctx(path: Path):  # type: ignore[misc]
        yield

# --- paths (all env-overridable for tests + advanced ops) ---------------
# Defaults + env resolution live in ephemeral_paths.EPHEMERAL_PATHS / path_for().

GUARDIAN_STATE_FILE_DEFAULT = default_for("guardian_state")
TRANSCRIPT_FILE_DEFAULT = default_for("transcript")
CONV_BACKEND_FILE_DEFAULT = default_for("conv_backend")
VOICE_PATH_FILE_DEFAULT = default_for("voice_path")
CONV_PIDFILE_DEFAULT = default_for("conv_pid")
VOICE_PATH_STALE_S = 60.0
VOICE_PATH_STALE_ENV = "REACHY_VOICE_PATH_STALE_S"
GUARDIAN_REQUEST_FILE_DEFAULT = default_for("guardian_request")
# M86 (Guard mode) — latest camera JPEG the guardian publishes for the WebUI.
CAMERA_FRAME_FILE_DEFAULT = default_for("camera_frame")
# M102 (Guard mode) — manual pan request. The WebUI WRITES one direction
# token (left/right/center); the guard PatrolController READS + CONSUMES it
# on its next sweep step and nudges its sweep target to the matching sweep
# extreme (left/right) or centre (0.0) — COOPERATIVELY, via its existing
# goto/sweep path; it never bypasses the sweep or opens a second motor owner
# (the PatrolController is the sole motor owner — M1.7/M62). One token per
# write; the patrol clears the file when it applies the request. tmpfs
# (RAM-backed on the Pi -> zero SD-card wear, wiped on reboot which is
# correct for a live, transient control request).
PAN_REQUEST_FILE_DEFAULT = default_for("guard_pan_request")

# Head-pitch override — the WebUI head-pitch slider WRITES a sticky absolute
# pitch (degrees, 0 = level, + = look up); the guard PatrolController READS it
# (non-destructively) each sweep step and, when set, applies it as the head pose
# on every pan instead of the sweep's coarse up/down hint. Sticky (a held nod),
# absent => no override (the sweep controls the head as before). Open-loop: this
# is the COMMANDED pitch, not a measured readback. tmpfs (transient, reset on
# reboot). Bounded so a junk/huge value never reaches create_head_pose.
HEAD_PITCH_FILE_DEFAULT = default_for("guard_head_pitch")
HEAD_PITCH_MAX_DEG = 30.0

# Patrol toggle — the WebUI WRITES a sticky on/off flag; the guard
# PatrolController READS it (non-destructively) at the top of each sweep step.
# When OFF the patrol holds its current position instead of advancing the
# automatic sweep — it still honours manual pan requests and still
# captures/detects (so lock-on works), it just stops panning around on its own.
# Unlike the one-shot pan request this is STICKY (read, never cleared) — it is a
# live mode, not a queued command. Absent file => ON (patrol active), so the
# default behaviour is byte-for-byte unchanged. tmpfs: a reboot restores the ON
# default, matching guard mode's own transient nature.
PATROL_ENABLED_FILE_DEFAULT = default_for("guard_patrol_enabled")

# Bound the transcript ring so a long session can't grow /tmp unbounded.
MAX_TRANSCRIPT_LINES = 500
# Issue #41 — same ceiling for the guardian verb queue. A wedged poll loop
# used to append forever on tmpfs; keep the newest verbs (an e-stop after a
# look_at flood must still land).
MAX_QUEUED_VERBS = 500

# --- M50.3.1 — activation-history feeds (state transitions + wake fires) ---
#
# Two append-only JSONL ledgers the WebUI Signals-tab "activations timeline"
# aggregates alongside the existing notifications.jsonl + auto-quiet-history.
# Unlike the live /tmp contracts above these PERSIST across a Pi reboot (XDG
# state dir, env-overridable) so the operator can scroll back through a log,
# not just read a point-in-time snapshot. Location matches auto-quiet-history
# (``state_paths.persistent_path`` -> ``~/.local/state/reachy/``) so every
# source ledger the timeline reads lives together. Each writer is bounded
# (whole-file rewrite, newest kept), atomic (tmp+rename via the shared
# ``_atomic_write_text``) and best-effort: it MUST NOT raise into the
# guardian's state-transition / wake-detect hot path.
MAX_GUARDIAN_STATE_HISTORY_LINES = 500
MAX_WAKE_EVENT_HISTORY_LINES = 500

# Control verbs the WebUI may write and the guardian poll-loop consumes.
# "sleep"/"wake" predate M59 (M8). M59 adds the two e-stop verbs.
VERB_SLEEP = "sleep"
VERB_SLEEP_FOR = "sleep_for"
VERB_WAKE = "wake"
VERB_KILL_MOTORS = "kill_motors"          # disable motors NOW, no goto_sleep animation
VERB_TERMINATE_CONV = "terminate_conv"    # kill the conv LLM process, re-arm wakeword
# M71 — operator simulates a wake-word hit from the WebUI (no mic). Carries the
# model name as an argument so the guardian fires the full wake path for the
# chosen wake-word (persona switch + greet + conv start), exactly as if the mic
# had heard it. The arg rides on line 0 as ``simulate_wake:<model>`` (see
# write_guardian_request); the legacy two-line action\nreason payload still parses.
VERB_SIMULATE_WAKE = "simulate_wake"
# M86 (Guard mode) — the WebUI/guardian toggle the subconscious "guard" posture
# (camera-streaming watch mode). Entering/exiting guard never changes default
# behaviour when guard mode is off.
VERB_ENTER_GUARD = "enter_guard"
VERB_EXIT_GUARD = "exit_guard"
# One-shot: capture + open-vocab locate + look_at_image / body pan.
# Arg is the free-text query (e.g. look_at:robot tank).
VERB_LOOK_AT = "look_at"
# Capture-only: publish one live JPEG to the camera-frame contract. No motors.
VERB_CAPTURE = "capture"
# Sleep lock (docs/SLEEP_LOCK.md): clear the persistent sleep lock WITHOUT waking
# (the robot stays asleep, but wake-words / waves work again). The ``wake``
# verb itself is the deliberate wake and also clears the lock.
VERB_SLEEP_UNLOCK = "sleep_unlock"
# Puppet / motors tab: level the head on the live motor owner (Guard / Sleep /
# Awake). Written by POST /control/reset_head. Issue #56 (C1): this and
# VERB_NUDGE were referenced by the route + guardian dispatch but never defined,
# so the route 500'd and every verb past VERB_CAPTURE raised AttributeError.
VERB_RESET_HEAD = "reset_head"
# Puppet joint nudge on the guardian-owned handle. Arg is ``<joint>,<delta_deg>``
# (see core.motor_nudge.parse_arg).
VERB_NUDGE = "nudge"
# Issue #54 — the operator re-enable for a ``kill_motors`` e-stop. The e-stop
# is a sticky latch: wake / sleep-lock unlock / respawn never clear it; only
# this verb does.
VERB_ENABLE_MOTORS = "enable_motors"
# Local-chat handoff into one guarded OpenAI Realtime session (no sleep).
VERB_HANDOFF_REALTIME = "handoff_realtime"
# Issue #89 — motors-off Statue on request (Sleep -> Statue rest + peek).
# Distinct from ``wake:statue`` (motors on, no chat). Aliases ``wake:statue_rest``,
# ``wake:rest`` and ``wake:motors_off`` dispatch to the same handler.
VERB_STATUE_REST = "statue_rest"
KNOWN_VERBS = frozenset(
    {VERB_SLEEP, VERB_SLEEP_FOR, VERB_WAKE, VERB_KILL_MOTORS, VERB_TERMINATE_CONV,
     VERB_SIMULATE_WAKE, VERB_ENTER_GUARD, VERB_EXIT_GUARD,
     VERB_LOOK_AT, VERB_CAPTURE, VERB_SLEEP_UNLOCK,
     VERB_RESET_HEAD, VERB_NUDGE, VERB_ENABLE_MOTORS,
     VERB_HANDOFF_REALTIME, VERB_STATUE_REST}
)
# ``wake:<arg>`` tokens that mean motors-off Statue rest, not motors-on Statue.
STATUE_REST_WAKE_ARGS = frozenset({"statue_rest", "rest", "motors_off"})
# Verbs that jump the queue (issue #56, C2): an e-stop must never wait behind a
# slow wake / look_at / guard entry queued ahead of it.
PRIORITY_VERBS = (VERB_KILL_MOTORS,)

# M102 — the three manual-pan directions the WebUI may request and the guard
# PatrolController honours cooperatively on its next sweep step. 'left'/'right'
# steer the sweep to its yaw extreme; 'center' to 0.0. Anything else is
# rejected at the write boundary (the POST route 400s) and ignored on read.
PAN_LEFT = "left"
PAN_RIGHT = "right"
PAN_CENTER = "center"
PAN_DIRECTIONS = frozenset({PAN_LEFT, PAN_RIGHT, PAN_CENTER})
# A manual pan request may also carry an ABSOLUTE body-yaw angle (radians) for
# the WebUI angle slider, written as ``angle:<float>``. The patrol clamps it to
# its own sweep extent; this bound is just a sanity guard so a junk/huge value
# never reaches the patrol. The token format keeps the contract human-readable
# and lets one file carry either a direction token or an angle.
PAN_ANGLE_PREFIX = "angle:"
PAN_ANGLE_MAX_RAD = math.pi  # |yaw| beyond this is rejected outright


def guardian_state_file() -> Path:
    return path_for("guardian_state")


def transcript_file() -> Path:
    return path_for("transcript")


def conv_backend_file() -> Path:
    return path_for("conv_backend")


def voice_path_file() -> Path:
    return path_for("voice_path")


def conv_pidfile() -> Path:
    return path_for("conv_pid")


def guardian_request_file() -> Path:
    return path_for("guardian_request")


def camera_frame_file() -> Path:
    return path_for("camera_frame")


def look_at_request_file() -> Path:
    return path_for("look_at_request")


def look_at_result_file() -> Path:
    return path_for("look_at_result")


def pan_request_file() -> Path:
    return path_for("guard_pan_request")


def patrol_enabled_file() -> Path:
    return path_for("guard_patrol_enabled")


def head_pitch_file() -> Path:
    return path_for("guard_head_pitch")


def guardian_state_history_file() -> Path:
    """M50.3.1 — persistent guardian state-transition ledger.

    Resolved via ``state_paths.persistent_path`` so it lives next to the
    auto-quiet history (``~/.local/state/reachy/guardian-state-history.jsonl``)
    and survives a Pi reboot. Env-overridable via
    ``REACHY_GUARDIAN_STATE_HISTORY_FILE`` (full path wins) so tests and the
    timeline reader stay in lockstep with the writer."""
    from .state_paths import persistent_path
    return persistent_path(
        "REACHY_GUARDIAN_STATE_HISTORY_FILE", "guardian-state-history.jsonl"
    )


def wake_event_history_file() -> Path:
    """M50.3.1 — persistent wake-word fire ledger.

    Companion to :func:`guardian_state_history_file`; default
    ``~/.local/state/reachy/wake-event-history.jsonl``. Env-overridable via
    ``REACHY_WAKE_EVENT_HISTORY_FILE``."""
    from .state_paths import persistent_path
    return persistent_path(
        "REACHY_WAKE_EVENT_HISTORY_FILE", "wake-event-history.jsonl"
    )


# Module-level constant resolved at import for callers that prefer the bare
# name (mirrors the env-override accessor above; tests that set the env before
# import — or use the accessor at call time — stay isolated either way).
CAMERA_FRAME_FILE = path_for("camera_frame")


# --- atomic write helper ------------------------------------------------


def _atomic_write_text(path: Path, text: str) -> bool:
    """Atomic tmp+rename write. Returns True on success, never raises."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".lc-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            return True
        finally:
            # If replace already moved tmp this is a no-op; otherwise clean up.
            try:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            except OSError:
                pass
    except Exception:  # pragma: no cover - defensive
        log.debug("atomic write failed for %s", path, exc_info=True)
        return False


def _atomic_write_bytes(path: Path, data: bytes) -> bool:
    """Atomic tmp+rename write for binary blobs. True on success, never raises."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".lc-", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            return True
        finally:
            try:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            except OSError:
                pass
    except Exception:  # pragma: no cover - defensive
        log.debug("atomic byte write failed for %s", path, exc_info=True)
        return False


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> bool:
    try:
        text = json.dumps(payload)
    except (TypeError, ValueError):
        log.debug("json encode failed for %s", path, exc_info=True)
        return False
    return _atomic_write_text(path, text)


_ROVER_CHARGE_STATES = {"unavailable", "connected", "settling", "disconnected"}
_ROVER_CHARGE_FRESH_S = 1.5


def write_rover_charge_status(state: str) -> bool:
    if state not in _ROVER_CHARGE_STATES:
        return False
    return _atomic_write_json(path_for("rover_charge_status"), {
        "state": state, "observed": time.monotonic(),
    })


def read_rover_charge_status() -> str:
    try:
        payload = json.loads(path_for("rover_charge_status").read_text())
    except (OSError, ValueError):
        return "unavailable"
    if not isinstance(payload, dict):
        return "unavailable"
    state, stamp = payload.get("state"), payload.get("observed")
    now = time.monotonic()
    if (
        isinstance(state, str) and state in _ROVER_CHARGE_STATES
        and type(stamp) in (int, float)
        and now - _ROVER_CHARGE_FRESH_S < stamp <= now
    ):
        return state
    return "unavailable"


# --- guardian state -----------------------------------------------------


def _read_guard_engaged(path: Path) -> bool:
    """Best-effort read of the on-disk ``guard_mode_engaged`` (issue #41)."""
    try:
        data = json.loads(path.read_text())
        return bool(data.get("guard_mode_engaged"))
    except Exception:
        return False


def write_guardian_state(
    state: str,
    *,
    wake_word_armed: bool = True,
    since_ts: float | None = None,
    guard_mode_engaged: bool = False,
    guard_locked_on: bool = False,
    guard_tracked_label: str | None = None,
    guard_body_yaw: float | None = None,
    guard_yaw_extent: float | None = None,
    sleep_locked: bool = False,
    motor_estop: bool = False,
    wake_origin: str | None = None,
    person_absent_s: float | None = None,
    statue: bool = False,
    noise_wake_listening: bool = False,
    antenna_indicator: dict | None = None,
    path: Path | None = None,
    preserve_guard: bool = True,
) -> bool:
    """Publish the guardian's current lifecycle state.

    ``state`` is one of the M8 state-machine names
    (SLEEPING/IDLE/LISTENING/THINKING/SPEAKING/MUTED). ``wake_word_armed``
    reflects whether the wake-word listener is actively able to fire.
    ``guard_mode_engaged`` (M86) reflects whether the subconscious "guard"
    posture is active; it defaults False so existing callers are unaffected.
    ``guard_locked_on`` (+ optional ``guard_tracked_label``) reflects whether the
    guard patrol is currently HEAD-TRACKING a target so the WebUI can show a
    "locked on" badge; both default to the not-tracking values so callers that
    omit them (every non-patrol publish) leave the lock-on cleared — a fresh
    full-overwrite payload, like ``guard_mode_engaged``, so it stays truthful.
    ``guard_body_yaw`` (+ ``guard_yaw_extent``) is the patrol's last commanded
    base yaw and its sweep extent (radians), so the WebUI angle slider can show
    the live position vs. the requested one; both default to None when unknown.
    ``sleep_locked`` (docs/SLEEP_LOCK.md) is True while the persistent sleep lock
    holds — the robot ignores wake-words / waves until a deliberate wake.
    ``motor_estop`` (issue #54) is True while the operator e-stop latch holds —
    motors stay off until the explicit ``enable_motors`` verb.
    ``wake_origin`` is how the robot last left SLEEPING (noise, wake_word,
    wave, web_ui, schedule, boot) so ``GET /state`` can show it.
    ``person_absent_s`` is seconds since the last face/person (None when
    vision is unavailable or has not produced a tick).
    ``noise_wake_listening`` (issue #259) is True while noise-to-Statue can
    fire. ``antenna_indicator`` is the listening indicator the guardian last
    commanded (``{"left": "up"|"down", "right": ...}``), None outside
    Sleep / Statue.

    ``preserve_guard`` (issue #41 leftover) — when True (default), the publish
    runs under a cross-process ``flock`` and ORs the on-disk
    ``guard_mode_engaged`` into the payload, so a concurrent cross-process
    publish cannot drop an engaged guard (last-write-wins). Set False for an
    explicit clear.
    """
    now = time.time()
    target = path or guardian_state_file()
    guard_engaged = bool(guard_mode_engaged)
    with _flock_ctx(target):
        if preserve_guard and not guard_engaged:
            guard_engaged = _read_guard_engaged(target)
        payload = {
            "online": True,
            "pid": os.getpid(),
            "state": str(state),
            "wake_word_armed": bool(wake_word_armed),
            "since_ts": float(since_ts) if since_ts is not None else now,
            "guard_mode_engaged": guard_engaged,
            "guard_locked_on": bool(guard_locked_on),
            "guard_tracked_label": (
                str(guard_tracked_label) if guard_tracked_label else None),
            "guard_body_yaw": (
                float(guard_body_yaw) if guard_body_yaw is not None else None),
            "guard_yaw_extent": (
                float(guard_yaw_extent) if guard_yaw_extent is not None else None),
            "sleep_locked": bool(sleep_locked),
            "motor_estop": bool(motor_estop),
            "wake_origin": str(wake_origin) if wake_origin else None,
            "person_absent_s": (
                float(person_absent_s) if person_absent_s is not None else None),
            "statue": bool(statue),
            "noise_wake_listening": bool(noise_wake_listening),
            "antenna_indicator": (
                dict(antenna_indicator) if antenna_indicator else None),
            "updated_at": now,
        }
        with _GUARDIAN_STATE_LOCK:
            return _atomic_write_json(target, payload)


# Issue #56 (C6) — guardian liveness. The state file used to be written only
# on a transition and never cleared, so after a crash / stop the WebUI kept
# painting the last state (Active / IDLE) forever. The guardian now
# heartbeats ``updated_at`` and marks the file stopped on shutdown; WebUI
# readers go through ``read_live_guardian_state`` which treats a stale or
# stopped file as offline.
_GUARDIAN_STATE_LOCK = threading.Lock()
# Readers treat a state file older than this as offline. The guardian
# heartbeats every 5 s, so 20 s tolerates a few missed beats under Pi load.
GUARDIAN_STATE_STALE_S_DEFAULT = 20.0


def guardian_state_stale_s() -> float:
    try:
        v = float(os.environ.get("REACHY_GUARDIAN_STATE_STALE_S", ""))
        return v if v > 0 else GUARDIAN_STATE_STALE_S_DEFAULT
    except ValueError:
        return GUARDIAN_STATE_STALE_S_DEFAULT


def _merge_guardian_state(updates: dict[str, Any], path: Path | None) -> bool:
    p = path or guardian_state_file()
    with _GUARDIAN_STATE_LOCK:
        try:
            data = json.loads(p.read_text()) if p.exists() else None
        except Exception:
            data = None
        if not isinstance(data, dict):
            return False
        data.update(updates)
        return _atomic_write_json(p, data)


def touch_guardian_heartbeat(path: Path | None = None) -> bool:
    """Refresh ``updated_at`` (+ ``online``) without touching ``since_ts`` or
    any other field. No-op (False) when no state has been published yet."""
    return _merge_guardian_state(
        {"updated_at": time.time(), "online": True}, path)


def mark_guardian_stopped(path: Path | None = None) -> bool:
    """Shutdown: keep the last state for diagnostics but flag it offline."""
    now = time.time()
    return _merge_guardian_state(
        {"online": False, "stopped_at": now, "updated_at": now}, path)


def guardian_state_liveness(
    data: dict[str, Any] | None, *, now: float | None = None,
    max_age_s: float | None = None,
) -> str:
    """``"online"`` | ``"stale"`` | ``"stopped"`` | ``"missing"``."""
    if not isinstance(data, dict):
        return "missing"
    if data.get("online") is False:
        return "stopped"
    if data.get("updated_at") is None:
        # Pre-heartbeat / hand-written file with no timestamp: nothing to judge
        # staleness by. Every real guardian publish carries updated_at.
        return "online"
    try:
        ts = float(data.get("updated_at"))
    except (TypeError, ValueError):
        return "stale"
    age = (now if now is not None else time.time()) - ts
    limit = max_age_s if max_age_s is not None else guardian_state_stale_s()
    return "online" if age <= limit else "stale"


def read_live_guardian_state(
    path: Path | None = None, *, max_age_s: float | None = None,
) -> dict[str, Any] | None:
    """``read_guardian_state`` for UI readers: None unless the guardian is
    demonstrably alive (fresh heartbeat, not marked stopped)."""
    data = read_guardian_state(path)
    if guardian_state_liveness(data, max_age_s=max_age_s) != "online":
        return None
    return data


def read_guardian_state(path: Path | None = None) -> dict[str, Any] | None:
    """Best-effort read. None on missing/corrupt.

    The returned dict always carries ``guard_mode_engaged`` (M86) and the lock-on
    fields (``guard_locked_on`` / ``guard_tracked_label``); they default to the
    not-engaged / not-tracking values when absent so state files written before
    those fields existed read back cleanly.
    """
    p = path or guardian_state_file()
    try:
        if not p.exists():
            return None
        data = json.loads(p.read_text())
        if not isinstance(data, dict):
            return None
        data.setdefault("guard_mode_engaged", False)
        data.setdefault("guard_locked_on", False)
        data.setdefault("guard_tracked_label", None)
        data.setdefault("guard_body_yaw", None)
        data.setdefault("guard_yaw_extent", None)
        data.setdefault("sleep_locked", False)
        data.setdefault("motor_estop", False)
        data.setdefault("wake_origin", None)
        data.setdefault("person_absent_s", None)
        data.setdefault("statue", False)
        return data
    except Exception:
        return None


# --- transcript + categorisation feed -----------------------------------


def append_transcript_event(
    *,
    text: str,
    role: str = "user",
    intent: str | None = None,
    primitives: list[str] | None = None,
    intensity: float | None = None,
    model: str | None = None,
    latency_s: float | None = None,
    announce_text: str | None = None,
    ts: float | None = None,
    path: Path | None = None,
) -> bool:
    """Append one heard-utterance + its LLM categorisation to the ring.

    Whole-file rewrite (read → append → trim to MAX_TRANSCRIPT_LINES →
    atomic replace) so readers never see a torn line. The file is on tmpfs
    so the O(n) rewrite is cheap and wears no disk.
    """
    p = path or transcript_file()
    event = {
        "ts": float(ts) if ts is not None else time.time(),
        "role": str(role),
        "text": str(text),
        "intent": intent,
        "primitives": list(primitives) if primitives is not None else [],
        "intensity": intensity,
        "model": model,
        "latency_s": latency_s,
        "announce_text": announce_text,
    }
    try:
        with _flock_ctx(p):
            lines: list[str] = []
            if p.exists():
                lines = p.read_text(encoding="utf-8").splitlines()
            lines.append(json.dumps(event))
            if len(lines) > MAX_TRANSCRIPT_LINES:
                lines = lines[-MAX_TRANSCRIPT_LINES:]
            return _atomic_write_text(p, "\n".join(lines) + "\n")
    except Exception:
        log.debug("append_transcript_event failed", exc_info=True)
        return False


def read_transcript_events(
    *,
    since_s: float | None = None,
    limit: int | None = None,
    path: Path | None = None,
) -> list[dict[str, Any]]:
    """Return parsed transcript events, oldest→newest.

    ``since_s`` keeps only events within the last N seconds. ``limit`` keeps
    only the most recent N. Malformed lines are skipped individually; a
    missing file yields ``[]``.
    """
    p = path or transcript_file()
    out: list[dict[str, Any]] = []
    try:
        if not p.exists():
            return []
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                out.append(obj)
    except Exception:
        return []
    if since_s is not None:
        cutoff = time.time() - float(since_s)
        out = [e for e in out if float(e.get("ts") or 0) >= cutoff]
    if limit is not None and limit >= 0:
        out = out[-limit:]
    return out


# --- M50.3.1 — activation-history ledgers (state transitions + wake) ------


def _append_bounded_jsonl(path: Path, event: dict[str, Any], max_lines: int) -> bool:
    """Append one event to a bounded JSONL ledger.

    Whole-file rewrite (read -> append -> trim to ``max_lines`` -> atomic
    replace) so a reader never sees a torn line, mirroring
    :func:`append_transcript_event`. Best-effort: any failure logs at debug
    and returns False rather than raising into the caller's hot path."""
    try:
        with _flock_ctx(path):
            lines: list[str] = []
            if path.exists():
                lines = path.read_text(encoding="utf-8").splitlines()
            lines.append(json.dumps(event))
            if len(lines) > max_lines:
                lines = lines[-max_lines:]
            return _atomic_write_text(path, "\n".join(lines) + "\n")
    except Exception:
        log.debug("append bounded jsonl failed for %s", path, exc_info=True)
        return False


def _read_jsonl_events(
    path: Path, *, since_s: float | None = None, limit: int | None = None,
) -> list[dict[str, Any]]:
    """Parse a JSONL ledger oldest->newest, skipping malformed lines.

    Missing file -> ``[]`` (never raises). ``since_s`` keeps only events whose
    ``ts`` is within the last N seconds; ``limit`` keeps the most-recent N."""
    out: list[dict[str, Any]] = []
    try:
        if not path.exists():
            return []
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                out.append(obj)
    except Exception:
        return []
    if since_s is not None:
        cutoff = time.time() - float(since_s)
        out = [e for e in out if float(e.get("ts") or 0) >= cutoff]
    if limit is not None and limit >= 0:
        out = out[-limit:]
    return out


def append_guardian_state_event(
    *,
    from_state: str,
    to_state: str,
    reason: str | None = None,
    ts: float | None = None,
    path: Path | None = None,
) -> bool:
    """M50.3.1 — log one guardian lifecycle transition (``from -> to``).

    Called from the guardian's single ``on_change`` listener so EVERY
    state transition (SLEEPING/IDLE/LISTENING/THINKING/SPEAKING/MUTED — and
    the guard engage/disengage that ride the same state machine) appends one
    line. Bounded + atomic + best-effort; never raises into the transition
    path."""
    event = {
        "ts": float(ts) if ts is not None else time.time(),
        "from": str(from_state),
        "to": str(to_state),
        "reason": (str(reason) if reason is not None else None),
    }
    return _append_bounded_jsonl(
        path or guardian_state_history_file(),
        event, MAX_GUARDIAN_STATE_HISTORY_LINES,
    )


def read_guardian_state_history(
    *, since_s: float | None = None, limit: int | None = None,
    path: Path | None = None,
) -> list[dict[str, Any]]:
    """Parsed guardian transition ledger, oldest->newest. Missing file -> []."""
    return _read_jsonl_events(
        path or guardian_state_history_file(), since_s=since_s, limit=limit,
    )


def append_wake_event(
    *,
    model: str,
    score: float | None = None,
    state: str | None = None,
    ts: float | None = None,
    path: Path | None = None,
) -> bool:
    """M50.3.1 — log one wake-word fire (``model`` + detection ``score``).

    Called from the guardian's wake-detect callback so the activations
    timeline can show real wake events (model-name + score) instead of
    inferring them from heard text. Bounded + atomic + best-effort."""
    event = {
        "ts": float(ts) if ts is not None else time.time(),
        "model": str(model),
        "score": (float(score) if score is not None else None),
        "state": (str(state) if state is not None else None),
    }
    return _append_bounded_jsonl(
        path or wake_event_history_file(),
        event, MAX_WAKE_EVENT_HISTORY_LINES,
    )


def read_wake_events(
    *, since_s: float | None = None, limit: int | None = None,
    path: Path | None = None,
) -> list[dict[str, Any]]:
    """Parsed wake-event ledger, oldest->newest. Missing file -> []."""
    return _read_jsonl_events(
        path or wake_event_history_file(), since_s=since_s, limit=limit,
    )


# --- conversation backend identity --------------------------------------


def write_conv_backend(
    *,
    backend: str,
    display: str | None = None,
    model: str | None = None,
    connection_mode: str | None = None,
    path: Path | None = None,
) -> bool:
    """Publish which realtime API the conversation app is using."""
    payload = {
        "backend": str(backend),
        "display": display,
        "model": model,
        "connection_mode": connection_mode,
        "updated_at": time.time(),
    }
    return _atomic_write_json(path or conv_backend_file(), payload)


def read_conv_backend(path: Path | None = None) -> dict[str, Any] | None:
    p = path or conv_backend_file()
    try:
        if not p.exists():
            return None
        data = json.loads(p.read_text())
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def voice_path_stale_s() -> float:
    raw = (os.environ.get(VOICE_PATH_STALE_ENV) or "").strip()
    if not raw:
        return VOICE_PATH_STALE_S
    try:
        val = float(raw)
    except ValueError:
        return VOICE_PATH_STALE_S
    return val if val >= 0 else VOICE_PATH_STALE_S


def _voice_path_pid_alive(pid: Any) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except PermissionError:
        return True
    except (OSError, TypeError, ValueError):
        return False


def write_voice_path(
    path: str,
    *,
    reason: str = "",
    updated_at: float | None = None,
    pid: int | None = None,
    file: Path | None = None,
    pipeline_catalog: dict | None = None,
    pipeline_error: str | None = None,
    worker_status: str | None = None,
) -> bool:
    """Publish the live voice path for the WebUI (separate process)."""
    payload = {
        "voice_path": str(path),
        "reason": str(reason or ""),
        "updated_at": float(updated_at) if updated_at is not None else time.time(),
        "pid": int(pid) if pid is not None else os.getpid(),
    }
    if pipeline_catalog is not None:
        payload["pipeline_catalog"] = pipeline_catalog
    if pipeline_error:
        payload["pipeline_error"] = pipeline_error
    if worker_status:
        payload["worker_status"] = worker_status
    return _atomic_write_json(file or voice_path_file(), payload)


def read_voice_path(
    *,
    stale_s: float | None = None,
    now: float | None = None,
    path: Path | None = None,
) -> dict[str, Any] | None:
    """Live voice-path snapshot. Missing/corrupt → None; stale → unknown.

    A live writer pid keeps the snapshot even past ``stale_s`` so a
    conversation longer than 60 s does not flip to unknown. A dead writer
    is stale immediately.
    """
    p = path or voice_path_file()
    try:
        if not p.exists():
            return None
        data = json.loads(p.read_text())
        if not isinstance(data, dict):
            return None
    except Exception:
        return None
    pid = data.get("pid")
    if pid is not None and _voice_path_pid_alive(pid):
        return data
    if pid is not None and not _voice_path_pid_alive(pid):
        return {
            "voice_path": "unknown",
            "reason": "stale",
            "updated_at": data.get("updated_at"),
        }
    limit = voice_path_stale_s() if stale_s is None else float(stale_s)
    ts = data.get("updated_at")
    try:
        age = (time.time() if now is None else float(now)) - float(ts)
    except (TypeError, ValueError):
        age = limit + 1.0
    if limit >= 0 and age > limit:
        return {
            "voice_path": "unknown",
            "reason": "stale",
            "updated_at": ts,
        }
    return data


def configured_voice_path_label() -> str:
    """Configured path for /routing and /state before a live write exists."""
    try:
        from reachy_subconscious_expression_app.conversation import voice_mode as vm
        mode = vm.current()
        if mode == vm.MODE_AUTO:
            return "pipecat auto (configured)"
        if mode == vm.MODE_PIPECAT:
            return "pipecat (configured)"
        if mode == vm.MODE_DIARIZE:
            return "diarize (configured)"
        if mode == vm.MODE_HARU:
            return "haru (configured)"
    except Exception:
        pass
    return "local (configured)"


def published_voice_path(
    *,
    stale_s: float | None = None,
    now: float | None = None,
    path: Path | None = None,
) -> str:
    snap = read_voice_path(stale_s=stale_s, now=now, path=path)
    if not snap:
        return configured_voice_path_label()
    raw = str(snap.get("voice_path") or "").strip()
    if not raw or raw == "unknown" or snap.get("reason") == "stale":
        return configured_voice_path_label()
    return raw


def clear_voice_path(path: Path | None = None) -> None:
    p = path or voice_path_file()
    try:
        p.unlink(missing_ok=True)
    except OSError:
        pass


# --- conv pidfile (for terminate-conversation) --------------------------


def write_conv_pid(pid: int | None = None, *, path: Path | None = None) -> bool:
    pid = int(pid) if pid is not None else os.getpid()
    return _atomic_write_text(path or conv_pidfile(), f"{pid}\n")


def read_conv_pid(path: Path | None = None) -> int | None:
    p = path or conv_pidfile()
    try:
        if not p.exists():
            return None
        return int(p.read_text().strip())
    except (OSError, ValueError):
        return None


def clear_conv_pid(path: Path | None = None) -> None:
    p = path or conv_pidfile()
    try:
        p.unlink(missing_ok=True)
    except OSError:
        pass


# --- control channel (shared with the M8 sleep/wake WebUI routes) -------


def write_guardian_request(
    verb: str, *, arg: str | None = None, path: Path | None = None
) -> bool:
    """Queue a control verb for the guardian poll-loop to consume.

    M71 — an optional ``arg`` is encoded inline on the verb line as
    ``verb:arg`` (e.g. ``simulate_wake:okay_nabu``).

    Verbs are **queued** (append a line), not last-writer-wins: rapid WebUI
    sequences like exit_guard → wake → terminate_conv must all run.

    Issue #56 (C2): the append is serialised with the consumer under an
    exclusive flock on ``<file>.lock``, so a verb written while the guardian
    drains the queue is neither lost (read → unlink window) nor run twice.

    Issue #41: trim to ``MAX_QUEUED_VERBS`` (newest kept), matching the other
    append-only rings in this module.
    """
    token = verb.strip()
    if not token:
        return False
    if arg is not None and str(arg).strip():
        token = f"{token}:{str(arg).strip()}"
    # One verb per line — an embedded newline would smuggle a second verb.
    token = token.replace("\r", " ").replace("\n", " ")
    p = path or guardian_request_file()
    try:
        with _flock_ctx(p):
            existing = ""
            if p.exists():
                try:
                    existing = p.read_text(encoding="utf-8")
                except OSError:
                    existing = ""
            lines = [ln for ln in existing.splitlines() if ln.strip()]
            lines.append(token)
            if len(lines) > MAX_QUEUED_VERBS:
                lines = lines[-MAX_QUEUED_VERBS:]
            return _atomic_write_text(p, "\n".join(lines) + "\n")
    except Exception:
        return False


def _parse_request_lines(raw: str) -> list[tuple[str, str | None]]:
    verbs: list[tuple[str, str | None]] = []
    for ln in raw.splitlines():
        tok = (ln or "").strip()
        if not tok:
            continue
        # Legacy two-line payload was action\nreason — a bare "request"
        # reason line is not a verb; skip it.
        if tok == "request" and verbs:
            continue
        action, _, arg = tok.partition(":")
        action = action.strip()
        if not action:
            continue
        verbs.append((action, (arg.strip() or None)))
    return verbs


def prioritise_requests(
    verbs: list[tuple[str, str | None]],
) -> list[tuple[str, str | None]]:
    """Stable reorder: ``PRIORITY_VERBS`` (e-stop) first, rest in FIFO order."""
    hi = [v for v in verbs if v[0] in PRIORITY_VERBS]
    lo = [v for v in verbs if v[0] not in PRIORITY_VERBS]
    return hi + lo


def drain_guardian_requests(
    path: Path | None = None,
) -> list[tuple[str, str | None]]:
    """Atomically take EVERY queued request (FIFO) and empty the queue.

    Holds the same flock as ``write_guardian_request`` across read + unlink,
    so a concurrent writer either lands before (and is returned) or after
    (and stays queued for the next drain). Never raises.
    """
    p = path or guardian_request_file()
    try:
        if not p.exists():
            return []
        with _flock_ctx(p):
            if not p.exists():
                return []
            raw = p.read_text(encoding="utf-8")
            p.unlink(missing_ok=True)
        return _parse_request_lines(raw)
    except OSError:
        return []


def discard_stale_guardian_requests(
    max_age_s: float = 10.0, path: Path | None = None,
) -> list[str]:
    """Startup hygiene (issue #56, C2): drop a queue left by a previous run.

    A request file older than ``max_age_s`` was written for a guardian that
    is gone (crash / restart); replaying a stale ``wake``/``sleep`` after a
    restart surprises the household. A file written in the last few seconds
    (e.g. an e-stop clicked during the restart) is kept. Returns the dropped
    tokens (for logging). Never raises.
    """
    p = path or guardian_request_file()
    try:
        if not p.exists():
            return []
        with _flock_ctx(p):
            if not p.exists():
                return []
            age = time.time() - p.stat().st_mtime
            if age <= max_age_s:
                return []
            raw = p.read_text(encoding="utf-8")
            p.unlink(missing_ok=True)
        return [f"{a}:{g}" if g else a for a, g in _parse_request_lines(raw)]
    except OSError:
        return []


def retain_priority_guardian_requests(
    path: Path | None = None,
) -> list[str]:
    """Sleep-locked boot hygiene (issues #55/#56): keep only ``PRIORITY_VERBS``.

    A leftover ``wake`` (or ``enable_motors``) in the queue must not clear the
    sleep lock / e-stop on the first poll after a restart. Appending
    ``kill_motors`` during deploy refreshes the file mtime, so
    ``discard_stale_guardian_requests`` would keep the whole queue — including
    that wake. Returns the dropped tokens (for logging). Never raises.
    """
    p = path or guardian_request_file()
    try:
        if not p.exists():
            return []
        with _flock_ctx(p):
            if not p.exists():
                return []
            raw = p.read_text(encoding="utf-8")
            verbs = _parse_request_lines(raw)
            keep = [v for v in verbs if v[0] in PRIORITY_VERBS]
            drop = [v for v in verbs if v[0] not in PRIORITY_VERBS]
            if not drop:
                return []
            if keep:
                body = "\n".join(
                    f"{a}:{g}" if g else a for a, g in keep
                ) + "\n"
                _atomic_write_text(p, body)
            else:
                p.unlink(missing_ok=True)
        return [f"{a}:{g}" if g else a for a, g in drop]
    except OSError:
        return []


def consume_guardian_request(path: Path | None = None) -> str | None:
    """Pop the next queued control verb (FIFO). Returns the verb or None.

    Returns only the bare verb token (any inline ``:arg`` is stripped). Use
    ``consume_guardian_request_full`` to recover the argument too.
    """
    verb, _arg = consume_guardian_request_full(path)
    return verb


def consume_guardian_request_full(
    path: Path | None = None,
) -> tuple[str | None, str | None]:
    """Pop the next queued request (FIFO). Returns ``(verb, arg)``.

    Leaves any remaining queue lines on disk so a multi-verb burst is not
    discarded. ``arg`` is the inline argument after the first ``:`` on the
    line, or None when absent. Serialised with writers under the queue flock.
    """
    p = path or guardian_request_file()
    try:
        if not p.exists():
            return None, None
        with _flock_ctx(p):
            if not p.exists():
                return None, None
            raw = p.read_text(encoding="utf-8")
            lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
            if not lines:
                p.unlink(missing_ok=True)
                return None, None
            first, rest = lines[0], lines[1:]
            if rest:
                _atomic_write_text(p, "\n".join(rest) + "\n")
            else:
                p.unlink(missing_ok=True)
        verb, _, arg = first.partition(":")
        return (verb.strip() or None), (arg.strip() or None)
    except OSError:
        return None, None
    except IndexError:
        return None, None


def peek_guardian_request_queue(path: Path | None = None) -> list[str]:
    """Non-destructive list of queued verb tokens (for tests / diagnostics)."""
    p = path or guardian_request_file()
    try:
        if not p.exists():
            return []
        return [ln.strip() for ln in p.read_text(encoding="utf-8").splitlines()
                if ln.strip()]
    except OSError:
        return []


# --- camera frame (Guard mode live view, M86) ---------------------------


def write_camera_frame(jpeg_bytes: bytes, *, path: Path | None = None) -> bool:
    """Publish the latest camera JPEG for the WebUI guard view.

    Atomic tmp+rename of the raw bytes so a reader never sees a half-written
    frame. Best-effort: returns True on success, False on any failure, and
    never raises into the producer's frame loop.
    """
    return _atomic_write_bytes(path or camera_frame_file(), bytes(jpeg_bytes))


def clear_camera_frame() -> None:
    """Remove the transient JPEG on Sleep. Best-effort like publishing."""
    try:
        camera_frame_file().unlink(missing_ok=True)
    except OSError:
        pass


def read_camera_frame(path: Path | None = None) -> bytes | None:
    """Best-effort read of the latest camera JPEG. None on missing/unreadable.

    Never raises; the WebUI calls this on every poll and must degrade to "no
    frame yet" rather than error.
    """
    p = path or camera_frame_file()
    try:
        if not p.exists():
            return None
        return p.read_bytes()
    except OSError:
        return None


def camera_frame_age_s(path: Path | None = None) -> float | None:
    """Age of the live camera JPEG in seconds, or None if missing."""
    p = path or camera_frame_file()
    try:
        if not p.exists():
            return None
        return max(0.0, time.time() - p.stat().st_mtime)
    except OSError:
        return None


def write_look_at_request(query: str, *, path: Path | None = None) -> bool:
    """Queue a look-at query for the motor owner (guardian oneshot or patrol)."""
    q = (query or "").strip()
    if not q:
        return False
    return _atomic_write_json(path or look_at_request_file(), {
        "query": q,
        "ts": time.time(),
    })


def consume_look_at_request(path: Path | None = None) -> str | None:
    """Read + delete the pending look-at query. None if absent/malformed."""
    p = path or look_at_request_file()
    try:
        if not p.exists():
            return None
        raw = p.read_text(encoding="utf-8")
        p.unlink(missing_ok=True)
    except OSError:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        # Bare query string is also accepted.
        q = (raw or "").strip()
        return q or None
    if isinstance(data, dict):
        q = str(data.get("query") or "").strip()
        return q or None
    return None


# Issue #36 — two concurrent /look_at waiters share one result file. Keep a
# short ring so a later pending write cannot erase the earlier query's done
# payload. GET /look_at still reads the newest head.
MAX_LOOK_AT_RESULTS = 8


def _look_at_result_head(data: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(data, dict):
        return None
    return {k: v for k, v in data.items() if k != "recent"}


def write_look_at_result(payload: dict[str, Any], *, path: Path | None = None) -> bool:
    """Publish a look-at outcome. Newest head + a short ``recent`` ring."""
    body = dict(payload)
    body.pop("recent", None)
    body.setdefault("ts", time.time())
    p = path or look_at_result_file()
    try:
        with _flock_ctx(p):
            prev = read_look_at_result(p)
            older: list[dict[str, Any]] = []
            if isinstance(prev, dict):
                older.extend(
                    x for x in (prev.get("recent") or []) if isinstance(x, dict)
                )
                head = _look_at_result_head(prev)
                if head:
                    older.append(head)
            older.append(body)
            older = older[-MAX_LOOK_AT_RESULTS:]
            out = dict(body)
            out["recent"] = older[:-1]
            return _atomic_write_json(p, out)
    except Exception:
        return False


def read_look_at_result(path: Path | None = None) -> dict[str, Any] | None:
    """Best-effort last look-at outcome. None if missing/unreadable."""
    p = path or look_at_result_file()
    try:
        if not p.exists():
            return None
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def look_at_result_for(
    query: str, path: Path | None = None,
) -> dict[str, Any] | None:
    """Newest result whose ``query`` matches, searching the recent ring."""
    q = (query or "").strip()
    if not q:
        return None
    data = read_look_at_result(path)
    if not isinstance(data, dict):
        return None
    head = _look_at_result_head(data) or {}
    older = [x for x in (data.get("recent") or []) if isinstance(x, dict)]
    for item in (head, *reversed(older)):
        if str(item.get("query") or "").strip() == q:
            return dict(item)
    return None


# --- manual pan request (Guard mode WebUI controls, M102) ---------------
#
# The WebUI POST /guard/pan handler WRITES one direction token here; the guard
# PatrolController CONSUMES it at the top of its next sweep step and steers its
# sweep to the matching extreme/centre via its existing goto/sweep path. The
# write is atomic (tmp+rename) so the patrol never reads a torn token; the
# read+consume deletes the file so a single click moves the patrol exactly once.
# A new write before the patrol consumes simply replaces the pending token
# (last-writer-wins) — the operator's most recent intent is what the patrol
# honours. Every helper is best-effort and MUST NOT raise into a caller's hot
# path (the route's request handler or the patrol's sweep step).


def _parse_pan_token(raw: str | None) -> str | float | None:
    """Parse a stored pan token into a direction string, a yaw float, or None.

    ``left``/``right``/``center`` -> the direction string; ``angle:<float>`` ->
    the float yaw in radians (finite + within ``PAN_ANGLE_MAX_RAD``); anything
    else (empty, junk, out-of-range, non-finite) -> None. Never raises."""
    token = (raw or "").strip().lower()
    if token in PAN_DIRECTIONS:
        return token
    if token.startswith(PAN_ANGLE_PREFIX):
        try:
            val = float(token[len(PAN_ANGLE_PREFIX):])
        except ValueError:
            return None
        if not math.isfinite(val) or abs(val) > PAN_ANGLE_MAX_RAD:
            return None
        return val
    return None


def write_pan_request(
    value: str | float, *, path: Path | None = None
) -> bool:
    """Queue a manual pan request for the guard patrol to honour.

    ``value`` is either a direction (one of ``PAN_DIRECTIONS`` —
    left/right/center) OR an absolute body-yaw ANGLE in radians (int/float, for
    the WebUI slider), stored as ``angle:<float>``. A bad direction, a
    non-finite/out-of-range angle, or any I/O failure returns False and writes
    nothing so junk can never reach the patrol. Atomic tmp+rename; never raises
    into the route handler."""
    if isinstance(value, bool):  # guard: bool is an int subclass, not an angle
        return False
    if isinstance(value, (int, float)):
        if not math.isfinite(value) or abs(value) > PAN_ANGLE_MAX_RAD:
            return False
        token = f"{PAN_ANGLE_PREFIX}{float(value):.5f}"
    else:
        token = (value or "").strip().lower()
        if token not in PAN_DIRECTIONS:
            return False
    return _atomic_write_text(path or pan_request_file(), token + "\n")


def read_pan_request(path: Path | None = None) -> str | float | None:
    """Non-destructive peek at the pending pan request.

    Returns the queued direction token (one of ``PAN_DIRECTIONS``), an absolute
    yaw float (radians), or None when there is no request, the file is empty, or
    the token is unrecognised (malformed -> ignored, never raised). Use
    ``consume_pan_request`` to read + clear in one step (what the patrol calls)."""
    p = path or pan_request_file()
    try:
        if not p.exists():
            return None
        raw = p.read_text(encoding="utf-8")
    except OSError:
        return None
    return _parse_pan_token(raw)


def consume_pan_request(path: Path | None = None) -> str | float | None:
    """Read + delete the pending pan request. Returns the token, a yaw, or None.

    Called by the guard PatrolController at the top of each sweep step: a
    recognised direction token or absolute yaw float is returned and the file is
    cleared so the request fires exactly ONCE; a missing/empty/malformed file
    returns None and is cleared if present (so a junk write can't wedge the
    patrol by sticking around). Best-effort: never raises into the sweep step."""
    p = path or pan_request_file()
    try:
        if not p.exists():
            return None
        raw = p.read_text(encoding="utf-8")
        p.unlink(missing_ok=True)
    except OSError:
        return None
    return _parse_pan_token(raw)


def write_patrol_enabled(enabled: bool, *, path: Path | None = None) -> bool:
    """Set the sticky patrol on/off flag the guard patrol reads each step.

    Writes ``1`` (patrol panning enabled) or ``0`` (paused — hold position).
    Atomic tmp+rename; returns True on success and never raises into the route
    handler. Read back with :func:`read_patrol_enabled`."""
    return _atomic_write_text(
        path or patrol_enabled_file(), ("1" if enabled else "0") + "\n")


def read_patrol_enabled(path: Path | None = None) -> bool:
    """Read the sticky patrol on/off flag (non-destructive).

    Returns True when automatic panning is enabled — the DEFAULT when the file
    is absent, empty, malformed, or unreadable, so a missing/junk flag can never
    silently freeze the patrol. Only an explicit ``0`` disables it. Best-effort:
    never raises into the sweep step."""
    p = path or patrol_enabled_file()
    try:
        if not p.exists():
            return True
        raw = p.read_text(encoding="utf-8").strip()
    except OSError:
        return True
    return raw != "0"


def write_head_pitch(deg: float | None, *, path: Path | None = None) -> bool:
    """Set (or clear) the sticky head-pitch override the guard patrol applies.

    ``deg`` is an absolute pitch in degrees (0 = level, + = look up), clamped at
    the WRITE boundary to ``±HEAD_PITCH_MAX_DEG``: a non-finite value returns
    False and writes nothing, but an in-direction over-range value is CLAMPED (so
    the slider can't ask past the safe range yet a slightly-off value still
    applies). ``deg=None`` CLEARS the override (deletes the file) so the sweep
    controls the head again. Atomic tmp+rename; never raises into the route."""
    p = path or head_pitch_file()
    if deg is None:
        try:
            p.unlink(missing_ok=True)
            return True
        except OSError:
            return False
    if isinstance(deg, bool) or not isinstance(deg, (int, float)):
        return False
    if not math.isfinite(deg):
        return False
    clamped = max(-HEAD_PITCH_MAX_DEG, min(HEAD_PITCH_MAX_DEG, float(deg)))
    return _atomic_write_text(p, f"{clamped:.3f}\n")


def read_head_pitch(path: Path | None = None) -> float | None:
    """Read the sticky head-pitch override (degrees), or None when unset.

    None — the DEFAULT — means no override, so the sweep controls the head pose
    exactly as before. Returns None for an absent/empty/malformed/out-of-range or
    unreadable file (fail-safe: a junk value can never drive the head to a wild
    pitch). Non-destructive. Never raises into the sweep step."""
    p = path or head_pitch_file()
    try:
        if not p.exists():
            return None
        raw = p.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    try:
        val = float(raw)
    except ValueError:
        return None
    if not math.isfinite(val) or abs(val) > HEAD_PITCH_MAX_DEG:
        return None
    return val
