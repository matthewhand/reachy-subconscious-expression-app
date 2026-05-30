"""Strip the conversation model's body-motion tools (M79).

By M62 the folded conv loop is already motor-free: its expressive tool calls
(``play_emotion`` / ``dance`` / ``move_head`` …) are rerouted to the subconscious
through :class:`ConvMovementBridge` rather than commanding motors. But the conv
realtime model was still *shown* those tools and still called them — and every
call collapsed to a bland ``acknowledge/calm`` in the bridge's keyword bucket,
making the robot's conversational body language monotonous.

The decision (user, 2026-05-30): the subconscious's transcript-driven chooser
(:class:`ExpressionLLM`, M78) should be the **sole** source of conversational
body language. So we remove the body-motion tools from the conv model entirely
— it can neither see them (they're dropped from the spec advertised to the
realtime session) nor call them (they're dropped from the dispatch registry).

We do this at the same loose seam as everything else in the fold: filter conv's
tool-registry **module globals** for the duration of the conv session and
restore them after — never editing the vendor package. Both globals matter:

  * ``ALL_TOOL_SPECS`` — what ``get_tool_specs()`` advertises to the OpenAI /
    Gemini realtime session (so the model never learns the tools exist).
  * ``ALL_TOOLS`` — what ``_dispatch_tool_call`` looks up to execute (so a
    stale/hallucinated call still can't fire a gesture).

Both are read as module globals at call time, so reassigning them on the
``core_tools`` module takes effect immediately and reverts cleanly.
"""

from __future__ import annotations

import logging

log = logging.getLogger("conscious.conv_tools")

# The conv tools that produce body motion. Names are the tools' ``.name``
# attributes (verified against the installed conv package). Vision/no-op tools
# (``camera``, ``do_nothing``) are intentionally left in place — only motion is
# handed to the subconscious.
MOTION_TOOL_NAMES = frozenset({
    "play_emotion",
    "dance",
    "stop_dance",
    "stop_emotion",
    "move_head",
    "head_tracking",
})


def strip_motion_tools(names: frozenset[str] = MOTION_TOOL_NAMES):
    """Remove the body-motion tools from conv's registry for this session.

    Returns an opaque restore token (the saved originals) to hand back to
    :func:`restore_motion_tools`, or ``None`` if conv's tool module could not be
    imported (best-effort — a stripping failure must never block the conv loop).
    """
    try:
        import reachy_mini_conversation_app.tools.core_tools as core
    except Exception:
        log.debug("conv core_tools not importable — motion-tool strip skipped",
                  exc_info=True)
        return None
    try:
        saved_tools = dict(core.ALL_TOOLS)
        saved_specs = list(core.ALL_TOOL_SPECS)
        core.ALL_TOOLS = {
            n: t for n, t in core.ALL_TOOLS.items() if n not in names
        }
        core.ALL_TOOL_SPECS = [
            s for s in core.ALL_TOOL_SPECS if s.get("name") not in names
        ]
        removed = sorted(n for n in names if n in saved_tools)
        kept = sorted(core.ALL_TOOLS)
        log.info("stripped conv motion tools %s; remaining tools: %s",
                 removed, kept)
        return (saved_tools, saved_specs)
    except Exception:
        log.exception("motion-tool strip failed (non-fatal)")
        return None


def restore_motion_tools(token) -> None:
    """Restore conv's tool registry from a :func:`strip_motion_tools` token.

    Safe with ``None`` (nothing was stripped). Best-effort — any failure is
    swallowed; the globals will simply be re-initialised on the next conv import.
    """
    if token is None:
        return
    try:
        import reachy_mini_conversation_app.tools.core_tools as core
        saved_tools, saved_specs = token
        core.ALL_TOOLS = saved_tools
        core.ALL_TOOL_SPECS = saved_specs
        log.info("restored conv tool registry (%d tools)", len(saved_tools))
    except Exception:
        log.debug("motion-tool restore failed (non-fatal)", exc_info=True)
