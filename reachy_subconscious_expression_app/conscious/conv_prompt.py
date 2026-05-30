"""Strip the conversation prompt's movement/expression instructions (M80).

M79 removed the conv realtime model's body-motion *tools* (``play_emotion`` /
``dance`` / ``move_head`` / ``head_tracking`` …) so the subconscious's
transcript-driven chooser (:class:`ExpressionLLM`, M78) is the sole driver of
conversational body language. But the realtime model is still handed conv's
vendor prompt (``default_prompt.txt``), whose "## TOOL & MOVEMENT RULES" section
still *tells the model it can move its head and toggle head tracking* — tools
that no longer exist. That stale guidance invites the model to narrate gestures
it can't perform ("let me look over there…"), reintroducing exactly the
"talking to the default conversation app" feel the user flagged.

This module removes those movement lines from the session instructions for the
duration of a folded conv session and appends one authoritative clause making
the new contract explicit: the body is animated automatically; don't move,
gesture, or describe doing so. The camera line is preserved — ``camera`` is a
KEPT tool (M79 left vision in place).

Same loose seam as the rest of the fold: we never edit the vendor prompt file.
Instead we wrap ``prompts.get_session_instructions`` so it post-processes the
loaded text. The two realtime handlers bind that function by NAME at module top
(``from ...prompts import get_session_instructions`` in ``openai_realtime`` and
``gemini_live``), so a wrap on the ``prompts`` module alone wouldn't reach an
already-imported handler. We therefore patch the function on the ``prompts``
module AND rebind it on every already-imported handler module that holds a
reference — and restore all of them on teardown.
"""

from __future__ import annotations

import logging
import sys

log = logging.getLogger("conscious.conv_prompt")

# Handler modules that do ``from ...prompts import get_session_instructions``
# at module top and call it by the bound name. We must rebind the symbol on
# each of these (if already imported) for the wrap to take effect this session.
_HANDLER_MODULES = (
    "reachy_mini_conversation_app.openai_realtime",
    "reachy_mini_conversation_app.gemini_live",
)

# Substrings identifying movement/expression instruction lines to drop. Matched
# case-insensitively against each stripped line. Kept deliberately narrow so an
# unrelated prompt edit (vendor churn) doesn't silently gut the instructions.
_DROP_LINE_MARKERS = (
    "the head can move",
    "head tracking",
)

# Authoritative clause appended after filtering. States the post-M79 contract
# so the voice model neither narrates nor attempts body motion.
_OVERRIDE_CLAUSE = (
    "## BODY & MOVEMENT\n"
    "You do not control your body. Your head, antennas, and gestures are "
    "animated automatically by a separate system that watches the "
    "conversation. Never describe, narrate, or offer to move, look around, "
    "tilt your head, dance, or gesture — just speak. There are no movement "
    "tools available to you."
)


def filter_instructions(text: str) -> str:
    """Remove movement/expression lines from ``text`` and append the override.

    Pure function (no I/O) so it's trivially unit-testable. Drops any line whose
    stripped, lower-cased form contains one of :data:`_DROP_LINE_MARKERS`, then
    appends :data:`_OVERRIDE_CLAUSE`.
    """
    kept = []
    for line in text.split("\n"):
        probe = line.strip().lower()
        if any(marker in probe for marker in _DROP_LINE_MARKERS):
            continue
        kept.append(line)
    body = "\n".join(kept).rstrip()
    return f"{body}\n\n{_OVERRIDE_CLAUSE}\n"


def install_prompt_filter():
    """Wrap ``get_session_instructions`` to strip movement guidance this session.

    Returns an opaque restore token to hand to :func:`remove_prompt_filter`, or
    ``None`` if conv's ``prompts`` module could not be imported (best-effort — a
    filtering failure must never block the conv loop).
    """
    try:
        import reachy_mini_conversation_app.prompts as prompts
    except Exception:
        log.debug("conv prompts not importable — prompt filter skipped",
                  exc_info=True)
        return None
    try:
        original = prompts.get_session_instructions

        def _wrapped() -> str:
            raw = original()
            try:
                return filter_instructions(raw)
            except Exception:
                log.exception("prompt filter failed — using raw instructions")
                return raw

        # Patch the source module (for any future lazy import) ...
        prompts.get_session_instructions = _wrapped  # type: ignore[assignment]
        # ... and rebind on every already-imported handler that holds its own
        # reference to the original by name.
        rebound = []
        for mod_name in _HANDLER_MODULES:
            mod = sys.modules.get(mod_name)
            if mod is not None and getattr(mod, "get_session_instructions", None) is original:
                mod.get_session_instructions = _wrapped  # type: ignore[attr-defined]
                rebound.append(mod_name)
        log.info("installed conv prompt filter (rebound handlers: %s)",
                 rebound or "none yet imported")
        return (original, rebound)
    except Exception:
        log.exception("prompt-filter install failed (non-fatal)")
        return None


def remove_prompt_filter(token) -> None:
    """Restore ``get_session_instructions`` from an :func:`install_prompt_filter`
    token. Safe with ``None``. Best-effort — failures are swallowed.
    """
    if token is None:
        return
    try:
        import reachy_mini_conversation_app.prompts as prompts
        original, rebound = token
        prompts.get_session_instructions = original  # type: ignore[assignment]
        for mod_name in rebound:
            mod = sys.modules.get(mod_name)
            if mod is not None:
                mod.get_session_instructions = original  # type: ignore[attr-defined]
        log.info("restored conv prompt loader")
    except Exception:
        log.debug("prompt-filter restore failed (non-fatal)", exc_info=True)
