"""Give the conversation model a ``silence`` tool (volume mute).

The folded conv model can talk, sleep (M81) and look (M88), but it has no way
to honour "be quiet" / "turn yourself down" without actually *ending* the
conversation. Sleep is too blunt — the user may want the robot to keep
listening but stop blaring. Volume on this host is a system-wide ALSA mixer
(``PCM``), not the robot link (see ``volume.py``), so muting it is a safe,
motor-free, connection-free action.

This tool ADDS one entry to conv's registry for the duration of a folded
session: ``silence``, whose handler calls ``VolumeController.set_percent(0)``
on a SHARED controller (the same one the guardian fades on sleep). Volume comes
back on the next genuine wake-word, where the guardian calls ``restore_full()``
— so muting here is intentionally a one-way "go quiet until summoned" action,
matching the user's mental model.

We add the tool at the same loose seam as M79's strip / M81's ``go_to_sleep`` /
M88's ``camera`` replacement: inject it into conv's two registry globals for the
session and restore them after — never editing the vendor package.

  * ``ALL_TOOLS`` — what ``_dispatch_tool_call`` looks up to execute.
  * ``ALL_TOOL_SPECS`` — what ``get_tool_specs()`` advertises to the realtime
    session (so the model learns the tool exists and when to use it).

The tool subclasses nothing from conv (it only needs an async ``__call__`` and a
``spec()``), so this module imports cleanly without the conv app installed and
is unit-testable against a fake ``core_tools`` and a fake VolumeController.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

log = logging.getLogger("conscious.conv_silence")

SILENCE_TOOL_NAME = "silence"

_DESCRIPTION = (
    "Go quiet / silence yourself by muting your speaker volume. Call this when "
    "the user asks you to be quiet, hush, turn it down, mute yourself, or stop "
    "making noise WITHOUT ending the conversation. You stay awake and listening; "
    "your volume returns automatically the next time you're woken with a wake "
    "word. Briefly acknowledge before going quiet."
)

_PARAMETERS_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "reason": {
            "type": "string",
            "description": "Short reason for going quiet, e.g. 'user asked me to hush'.",
        }
    },
    "required": [],
}


class SilenceTool:
    """A conv-compatible tool that mutes the ALSA volume to 0%.

    Matches conv's ``Tool`` duck-type — an async ``__call__(deps, **kwargs)``
    returning a result dict, plus a ``spec()`` for the advertised tool list —
    without importing conv's abstract base, so this stays import-safe. Holds the
    SHARED :class:`VolumeController` (the same one the guardian fades on sleep),
    captured at construction.
    """

    name = SILENCE_TOOL_NAME
    description = _DESCRIPTION
    parameters_schema = _PARAMETERS_SCHEMA

    def __init__(self, volume_controller: Any) -> None:
        self._volume = volume_controller

    def spec(self) -> Dict[str, Any]:
        """Realtime function spec — mirrors conv ``Tool.spec()`` shape."""
        return {
            "type": "function",
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters_schema,
        }

    async def __call__(self, deps: Any = None, **kwargs: Any) -> Dict[str, Any]:
        reason = str(kwargs.get("reason") or "model requested quiet")
        log.info("silence: muting volume to 0%% (reason=%s)", reason)
        try:
            # Latch first so the guardian's 5s chat re-assert cannot undo the
            # mute before set_percent lands (Refs #53).
            from ..audio.volume import set_chat_user_muted
            set_chat_user_muted(True)
            # set_percent never raises (logs + returns bool on amixer failure),
            # but belt-and-braces guard so the tool can NEVER raise into the
            # realtime tool-call loop.
            self._volume.set_percent(0)
        except Exception:
            log.exception("silence: set_percent(0) raised")
        # Confirm muted so the model tells the user it went quiet. We report
        # success even if amixer hiccuped (best-effort, never raise / error out)
        # — the model's spoken acknowledgement is the user-facing contract here.
        return {"ok": True, "muted": True}


def install_silence_tool(volume_controller: Any, tool: Optional[SilenceTool] = None):
    """Add the ``silence`` tool to conv's registry for this session.

    Injects into conv's two registry globals, capturing the SHARED
    ``volume_controller`` so the tool mutes the same mixer the guardian fades on
    sleep. Returns an opaque restore token (the saved registry globals) for
    :func:`remove_silence_tool`, or ``None`` if conv's tool module could not be
    imported (best-effort — must never block the conv loop).
    """
    try:
        import reachy_mini_conversation_app.tools.core_tools as core
    except Exception:
        log.debug("conv core_tools not importable — silence-tool install skipped",
                  exc_info=True)
        return None
    try:
        tool = tool or SilenceTool(volume_controller)
        saved_tools = dict(core.ALL_TOOLS)
        saved_specs = list(core.ALL_TOOL_SPECS)
        core.ALL_TOOLS = {**core.ALL_TOOLS, SILENCE_TOOL_NAME: tool}
        # Replace any stale spec of the same name, then append a fresh one.
        specs = [s for s in core.ALL_TOOL_SPECS if s.get("name") != SILENCE_TOOL_NAME]
        specs.append(tool.spec())
        core.ALL_TOOL_SPECS = specs
        log.info("installed conv silence tool; tools now: %s",
                 sorted(core.ALL_TOOLS))
        return (saved_tools, saved_specs)
    except Exception:
        log.exception("silence-tool install failed (non-fatal)")
        return None


def remove_silence_tool(token) -> None:
    """Restore conv's registry from an :func:`install_silence_tool` token.

    Safe with ``None``. Best-effort — failures are swallowed.
    """
    if token is None:
        return
    try:
        import reachy_mini_conversation_app.tools.core_tools as core
        saved_tools, saved_specs = token
        core.ALL_TOOLS = saved_tools
        core.ALL_TOOL_SPECS = saved_specs
        log.info("removed conv silence tool")
    except Exception:
        log.debug("silence-tool remove failed (non-fatal)", exc_info=True)
