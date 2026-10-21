"""Conversation tools so the model can switch Statue/Sleep itself (issue #96).

Semantics come from the advertised schema (an enum + descriptions), not from
phrase matching in code. ``set_mode`` writes the existing guardian verbs:

* ``statue_rest`` — motors-off Statue rest with head peek (#89 / #92)
* ``sleep:plain`` / ``sleep:lock`` — the same path ``go_to_sleep`` already uses

``go_to_sleep`` stays installed and is a thin alias of ``set_mode``. Every
mutating call returns ``{"ok", "say"}`` like the #65 settings tools. Speak the
confirmation, then the guardian ends the conversation as part of the verb
(sleep / statue_rest already hang up before resting). Refused under sleep lock
or e-stop.
"""
from __future__ import annotations

import contextvars
import logging
from typing import Any, Callable, Dict, List, Optional

from .conv_settings_tool import _Tool

log = logging.getLogger("conscious.conv_mode")

MODE_STATUE_REST = "statue_rest"
MODE_SLEEP = "sleep"
MODE_SLEEP_LOCK = "sleep_lock"
MODE_ENUM = (MODE_STATUE_REST, MODE_SLEEP, MODE_SLEEP_LOCK)

TOOL_NAMES = ("set_mode", "get_mode")

_CONFIRM = " Confirm the change to the user aloud in one short sentence."

_SET_MODE_DESCRIPTION = (
    "Switch Reachy's rest mode, then end this conversation. You MUST call "
    "this whenever the user asks to sleep, rest, take a break, stand still, "
    "go quiet, nap, or otherwise end the chat — a spoken farewell alone is "
    "not enough. Pick exactly one mode from the enum — do not invent a mode "
    "from their wording. "
    "statue_rest: motors-off Statue rest with a head peek so the camera can "
    "still see (stand still, rest the motors, keep watching). Use for take a "
    "break, go stand still, rest but keep an eye out, statue rest. "
    "sleep: plain Sleep — motors off, still listening; the wake word brings "
    "it back (a loud sound only stands it as a resting statue). Use for nap "
    "time or quiet without a lock request. "
    "sleep_lock: Sleep and ignore wake words until they unlock. Use ONLY for "
    "an explicit lock sleep / don't wake until I say so. "
    "Speak a brief confirmation aloud first (or as you call this). This ends "
    "the conversation after that reply, then the guardian switches mode. Do "
    "not keep chatting after you call it."
    + _CONFIRM
)

_GET_MODE_DESCRIPTION = (
    "Read Reachy's current operating mode so you can answer 'what mode are "
    "you in?'. Returns chat, statue (motors on), statue_rest (motors-off "
    "Statue with peek), sleep, sleep_lock, guard, or estop. Read-only: it "
    "never moves anything. Summarise it briefly aloud."
)


SleepSignal = Callable[..., bool]
StatueSignal = Callable[..., bool]

_defer = contextvars.ContextVar("mode_defer", default=False)
_ops: contextvars.ContextVar[Optional[List[Callable[[], bool]]]] = (
    contextvars.ContextVar("mode_ops", default=None)
)


def defer_mode_writes(on: bool) -> None:
    """When True, set_mode / go_to_sleep stash the guardian verb until flush.

    Per-task (contextvars) so a barge-in turn cannot drain another turn's
    pending Sleep. The local voice pipeline speaks the confirmation first,
    then flushes so Sleep does not hang up mid-sentence.
    """
    if on:
        _defer.set(True)
        _ops.set([])
        return
    leftover = _ops.get()
    if leftover:
        log.warning("discarding %d deferred mode write(s)", len(leftover))
    _ops.set(None)
    _defer.set(False)


def flush_deferred_mode_writes() -> None:
    """Write any stashed rest/sleep verbs for this task. Safe when empty."""
    ops = _ops.get()
    if not ops:
        return
    _ops.set([])
    for op in ops:
        try:
            op()
        except Exception:
            log.exception("deferred mode write failed")


def _maybe_defer(op: Callable[[], bool]) -> bool:
    if _defer.get():
        bucket = _ops.get()
        if bucket is None:
            bucket = []
            _ops.set(bucket)
        bucket.append(op)
        return True
    return bool(op())


def _blocked_reason() -> Optional[str]:
    from ..behaviours import estop_latch, sleep_lock

    if estop_latch.is_latched():
        return "I can't change mode — the e-stop is set."
    if sleep_lock.is_locked():
        return "I can't change mode — sleep is locked."
    return None


def _default_sleep_signal(reason: str, lock: bool = False) -> bool:
    from .conv_sleep_tool import _default_sleep_signal as _sleep

    return _sleep(reason, lock=lock)


def _default_statue_signal(reason: str) -> bool:
    from ..core import live_contracts

    log.info("set_mode: writing statue_rest verb (reason=%s)", reason)
    return live_contracts.write_guardian_request(live_contracts.VERB_STATUE_REST)


def _call_sleep_signal(signal: SleepSignal, reason: str, lock: bool) -> bool:
    """Match ``GoToSleepTool``: plain sleep is ``signal(reason)`` so older
    one-arg injectables keep working; lock passes ``lock=True``."""
    if lock:
        return signal(reason, lock=True)
    return signal(reason)


def request_mode(
    mode: str,
    reason: str = "",
    *,
    sleep_signal: Optional[SleepSignal] = None,
    statue_signal: Optional[StatueSignal] = None,
) -> Dict[str, Any]:
    """Dispatch a rest/sleep switch. Enum only — no phrase matching."""
    chosen = (mode or "").strip().lower()
    if chosen not in MODE_ENUM:
        return {
            "ok": False,
            "say": ("I can rest as a statue, go to sleep, or lock sleep. "
                    "Which would you like?"),
        }
    blocked = _blocked_reason()
    if blocked:
        return {"ok": False, "say": blocked}

    why = reason or f"model requested {chosen}"
    try:
        if chosen == MODE_STATUE_REST:
            signal = statue_signal or _default_statue_signal
            ok = bool(_maybe_defer(lambda: signal(why)))
            return {
                "ok": ok,
                "mode": chosen,
                "say": ("Okay, I'll stand still and rest my motors, but keep "
                        "an eye out." if ok else
                        "I couldn't switch to statue rest."),
            }
        lock = chosen == MODE_SLEEP_LOCK
        signal = sleep_signal or _default_sleep_signal
        ok = bool(_maybe_defer(lambda: _call_sleep_signal(signal, why, lock)))
        if not ok:
            return {"ok": False, "mode": chosen,
                    "say": "I couldn't go to sleep."}
        if lock:
            return {
                "ok": True,
                "mode": chosen,
                "say": ("Going to sleep and locking: I will ignore wake "
                        "words until you say a wake word and then "
                        "'unlock sleep', or 'wake up for real'."),
            }
        return {
            "ok": True,
            "mode": chosen,
            "say": "Going to sleep now — say the wake word to bring me back.",
        }
    except Exception:
        log.exception("set_mode: %s signal raised", chosen)
        return {"ok": False, "say": "Sorry, I couldn't change mode."}


def describe_mode() -> Dict[str, Any]:
    """Read-only snapshot of the live rest/chat mode."""
    from ..behaviours import estop_latch, sleep_lock
    from ..core import live_contracts
    from ..subconscious import motor_state

    gs = live_contracts.read_guardian_state() or {}
    locked = bool(sleep_lock.is_locked() or gs.get("sleep_locked"))
    estop = bool(estop_latch.is_latched() or gs.get("motor_estop"))
    guard = bool(gs.get("guard_mode_engaged"))
    state = str(gs.get("state") or "").upper()
    try:
        ms = motor_state.read_state() or {}
    except Exception:
        ms = {}
    at_rest = ms.get("motors_at_rest") is True

    if estop:
        mode, say = "estop", "E-stop is set. Motors stay off until you re-enable them."
    elif guard:
        mode, say = "guard", "I'm in Guard — patrolling and watching."
    elif locked:
        mode, say = ("sleep_lock",
                     "I'm in locked Sleep. I won't wake until you unlock.")
    elif state == "SLEEPING":
        mode, say = "sleep", "I'm in Sleep. Say the wake word to bring me back."
    elif state in {"LISTENING", "THINKING", "SPEAKING", "MUTED"}:
        mode, say = "chat", "I'm in conversation."
    elif state == "IDLE" and at_rest:
        mode, say = ("statue_rest",
                     "I'm in motors-off Statue rest, peeking so I can still see.")
    elif state == "IDLE":
        mode, say = "statue", "I'm standing in Statue, motors on."
    else:
        mode, say = "chat", "I'm awake and in conversation."

    return {
        "ok": True,
        "mode": mode,
        "state": state or None,
        "sleep_locked": locked,
        "motor_estop": estop,
        "say": say,
    }


class SetModeTool(_Tool):
    name = "set_mode"
    description = _SET_MODE_DESCRIPTION
    parameters_schema = {
        "type": "object",
        "properties": {
            "mode": {
                "type": "string",
                "enum": list(MODE_ENUM),
                "description": (
                    "statue_rest = motors-off Statue rest with peek; "
                    "sleep = plain Sleep; sleep_lock = Sleep with lock."
                ),
            },
            "reason": {
                "type": "string",
                "description": "Short reason, e.g. 'user asked to take a break'.",
            },
        },
        "required": ["mode"],
    }

    def __init__(
        self,
        sleep_signal: Optional[SleepSignal] = None,
        statue_signal: Optional[StatueSignal] = None,
    ) -> None:
        self._sleep_signal = sleep_signal
        self._statue_signal = statue_signal

    def run(self, **kw: Any) -> Dict[str, Any]:
        return request_mode(
            str(kw.get("mode") or ""),
            str(kw.get("reason") or ""),
            sleep_signal=self._sleep_signal,
            statue_signal=self._statue_signal,
        )


class GetModeTool(_Tool):
    name = "get_mode"
    description = _GET_MODE_DESCRIPTION

    def run(self, **kw: Any) -> Dict[str, Any]:
        try:
            return describe_mode()
        except Exception:
            log.exception("get_mode failed")
            return {"ok": False, "say": "Sorry, I couldn't read my mode."}


def build_mode_tools() -> List[_Tool]:
    return [SetModeTool(), GetModeTool()]
