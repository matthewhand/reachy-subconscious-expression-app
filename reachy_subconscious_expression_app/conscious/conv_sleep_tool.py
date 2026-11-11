"""Give the conversation model a ``go_to_sleep`` tool (M81).

Issue #96: this is a thin alias of ``set_mode(sleep|sleep_lock)`` — same
guardian verbs, same sleep-lock / e-stop refusal. Do not add a second
sleep path here.

The folded conv model can talk and think, but it has no way to *end* the
conversation: sleep/wake is owned by the guardian, not the realtime model. So
when a user says "goodbye, go to sleep" the model truthfully answers that it
can't — and the conversation (and the paid realtime session) keeps running
until something external sleeps it. In the folded app nothing does on its own:
the guardian's idle-sleep timer is gated by ``is_active()``, which is simply
"is the conv thread alive" — always true while awake.

M81 closes that gap by *adding* one tool to the conv model for the duration of
a folded session: ``go_to_sleep``. When the model calls it, the tool writes the
``sleep`` verb to the guardian's shared control channel — the exact same path
the WebUI's sleep control uses — and the guardian's poll loop runs its normal
``sleep()`` (goodbye motion, de-energize, re-arm the wake word). The model never
touches motors or the lifecycle directly; it just drops a request the single
owner (the guardian) executes.

We add the tool at the same loose seam as M79's *removal* of the motion tools:
inject it into conv's two registry globals for the session and restore them
after — never editing the vendor package.

  * ``ALL_TOOLS`` — what ``_dispatch_tool_call`` looks up to execute.
  * ``ALL_TOOL_SPECS`` — what ``get_tool_specs()`` advertises to the realtime
    session (so the model learns the tool exists and when to use it).

The tool subclasses nothing from conv (it only needs an async ``__call__`` and a
``spec()``), so this module imports cleanly without the conv app installed and
is unit-testable against a fake ``core_tools``.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Dict

log = logging.getLogger("conscious.conv_sleep")

SLEEP_TOOL_NAME = "go_to_sleep"

_DESCRIPTION = (
    "End the current conversation and put the robot to sleep. You MUST call "
    "this whenever the user asks to sleep, rest, go quiet, stop, power down, "
    "or otherwise end the conversation — a spoken farewell alone is not "
    "enough. The robot plays a short goodbye, powers down its motors, and "
    "waits for its wake word to be summoned again. Say a brief goodbye to the "
    "user before or as you call this. By default this is a plain sleep: the "
    "wake word (or a loud sound, which only brings the robot to a resting "
    "statue) brings it back. Set lock=true ONLY when the user explicitly asks "
    "to lock sleep or says not to wake until they say so; a locked robot "
    "ignores wake words until the user says 'unlock sleep' (after a wake word) "
    "or 'wake up for real'."
)

_PARAMETERS_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "reason": {
            "type": "string",
            "description": "Short reason for sleeping, e.g. 'user said goodbye'.",
        },
        "lock": {
            "type": "boolean",
            "description": ("True only on an explicit request to lock sleep "
                            "('lock sleep', 'don't wake until I say'). Default false."),
        },
    },
    "required": [],
}


def _default_sleep_signal(reason: str, lock: bool = False) -> bool:
    """Signal the guardian to sleep via the shared control channel.

    Reuses ``write_guardian_request(VERB_SLEEP)`` — the same file-backed verb
    the WebUI's sleep control writes and the guardian's ``_request_poll_loop``
    consumes — so the model-driven sleep takes the identical, already-tested
    path (goodbye animation, de-energize, re-arm wake word). The ``reason`` is
    logged here; the guardian's sleep handler ignores per-verb args.
    """
    from ..core import live_contracts

    # Issue #62: ``sleep:plain`` = no sleep lock (the voice default);
    # ``sleep:lock`` only on an explicit user request to lock.
    log.info("go_to_sleep: writing guardian sleep verb (reason=%s, lock=%s)",
             reason, lock)
    return live_contracts.write_guardian_request(
        live_contracts.VERB_SLEEP, arg="lock" if lock else "plain")


class GoToSleepTool:
    """A conv-compatible tool that asks the guardian to put the robot to sleep.

    Matches conv's ``Tool`` duck-type — an async ``__call__(deps, **kwargs)``
    returning a result dict, plus a ``spec()`` for the advertised tool list —
    without importing conv's abstract base, so this stays import-safe.
    """

    name = SLEEP_TOOL_NAME
    description = _DESCRIPTION
    parameters_schema = _PARAMETERS_SCHEMA

    def __init__(self, sleep_signal: Callable[[str], bool] = _default_sleep_signal) -> None:
        self._sleep_signal = sleep_signal

    def spec(self) -> Dict[str, Any]:
        """Realtime function spec — mirrors conv ``Tool.spec()`` shape."""
        return {
            "type": "function",
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters_schema,
        }

    async def __call__(self, deps: Any = None, **kwargs: Any) -> Dict[str, Any]:
        # Thin alias of set_mode (issue #96) — same refusal + verb path.
        from .conv_mode_tool import MODE_SLEEP, MODE_SLEEP_LOCK, request_mode

        reason = str(kwargs.get("reason") or "model requested sleep")
        lock = kwargs.get("lock") is True or str(kwargs.get("lock")).lower() == "true"
        out = request_mode(
            MODE_SLEEP_LOCK if lock else MODE_SLEEP,
            reason,
            sleep_signal=self._sleep_signal,
        )
        if not out.get("ok"):
            return {"status": "error",
                    "detail": out.get("say") or "sleep request was not accepted"}
        if lock:
            return {"status": "sleeping_locked",
                    "detail": out.get("say") or "Going to sleep and locking."}
        return {"status": "sleeping",
                "detail": out.get("say") or "Going to sleep now."}


def install_sleep_tool(tool: GoToSleepTool | None = None):
    """Add the ``go_to_sleep`` tool to conv's registry for this session.

    Returns an opaque restore token (the saved registry globals) for
    :func:`remove_sleep_tool`, or ``None`` if conv's tool module could not be
    imported (best-effort — must never block the conv loop).
    """
    try:
        import reachy_mini_conversation_app.tools.core_tools as core
    except Exception:
        log.debug("conv core_tools not importable — sleep-tool install skipped",
                  exc_info=True)
        return None
    try:
        tool = tool or GoToSleepTool()
        saved_tools = dict(core.ALL_TOOLS)
        saved_specs = list(core.ALL_TOOL_SPECS)
        core.ALL_TOOLS = {**core.ALL_TOOLS, SLEEP_TOOL_NAME: tool}
        # Replace any stale spec of the same name, then append a fresh one.
        specs = [s for s in core.ALL_TOOL_SPECS if s.get("name") != SLEEP_TOOL_NAME]
        specs.append(tool.spec())
        core.ALL_TOOL_SPECS = specs
        log.info("installed conv go_to_sleep tool; tools now: %s",
                 sorted(core.ALL_TOOLS))
        return (saved_tools, saved_specs)
    except Exception:
        log.exception("sleep-tool install failed (non-fatal)")
        return None


def remove_sleep_tool(token) -> None:
    """Restore conv's registry from an :func:`install_sleep_tool` token.

    Safe with ``None``. Best-effort — failures are swallowed.
    """
    if token is None:
        return
    try:
        import reachy_mini_conversation_app.tools.core_tools as core
        saved_tools, saved_specs = token
        core.ALL_TOOLS = saved_tools
        core.ALL_TOOL_SPECS = saved_specs
        log.info("removed conv go_to_sleep tool")
    except Exception:
        log.debug("sleep-tool remove failed (non-fatal)", exc_info=True)
