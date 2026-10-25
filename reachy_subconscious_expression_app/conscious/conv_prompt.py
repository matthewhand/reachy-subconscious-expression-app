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

**Lazy-import seam (M24 bug6).** The vendor imports the realtime handler
*lazily* inside ``run()`` — i.e. *after* :func:`install_prompt_filter` has
already executed. At install time the handler module is therefore absent from
``sys.modules``, so an install that only rebinds *already-imported* handlers
that still hold the *original* function cannot reach it; the handler later does
``from ...prompts import get_session_instructions`` and binds straight to the
wrapper. A naïve teardown that restores only the handlers captured at install
time then leaves that lazily-bound wrapper pinned on the handler module forever,
and across sessions the identity-against-original guard never matches again. To
make the filter removable from a lazily-imported handler we *tag* our wrapper
(:data:`_FILTER_TAG`) and stash the true vendor original on it
(:data:`_ORIGINAL_ATTR`); install and remove then detect/replace/unwrap any
binding that is our tagged wrapper — not merely the ones that still equal the
original. Install is idempotent (it unwraps before re-wrapping, never nesting),
and remove fully restores the vendor original even on an already-imported (or
lazily-bound) handler.
"""

from __future__ import annotations

import logging
import sys

log = logging.getLogger("conscious.conv_prompt")

# Handler modules that do ``from ...prompts import get_session_instructions``
# at module top and call it by the bound name. We must rebind the symbol on
# each of these (if already imported) for the wrap to take effect this session.
#
# NOTE: the vendor imports these LAZILY inside run() (after install ran), so a
# handler is frequently NOT in sys.modules at install time. install/remove
# therefore also scan these names at *remove* time and reclaim any binding that
# carries our tag (see _FILTER_TAG), not just the ones recorded at install.
_HANDLER_MODULES = (
    "reachy_mini_conversation_app.openai_realtime",
    "reachy_mini_conversation_app.gemini_live",
    "reachy_subconscious_expression_app.conversation.huggingface_realtime",
    "reachy_subconscious_expression_app.conversation.local_pipeline",
)

# Attribute stamped on our wrapper so it is recognisable by identity-independent
# inspection: any binding carrying this is one of *our* filters (possibly from
# an earlier session) and is safe to unwrap/replace. Distinguishes our wrapper
# from an unrelated function a handler legitimately holds — those we never touch.
_FILTER_TAG = "_reachy_prompt_filter"
# Attribute on our wrapper holding the TRUE vendor original it wraps, so we can
# restore the genuine function even from a stale wrapper we did not create this
# session (and unwrap idempotently without nesting wrappers).
_ORIGINAL_ATTR = "_reachy_prompt_filter_original"


def _is_our_filter(fn) -> bool:
    """True iff ``fn`` is one of our tagged prompt-filter wrappers."""
    return callable(fn) and getattr(fn, _FILTER_TAG, False) is True


def _unwrap(fn):
    """Return the underlying vendor original if ``fn`` is our wrapper, else ``fn``.

    Idempotent and safe on arbitrary callables: a non-wrapper is returned
    unchanged, and a wrapper resolves to the genuine vendor function it stashed.
    """
    if _is_our_filter(fn):
        return getattr(fn, _ORIGINAL_ATTR, fn)
    return fn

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
    "tools available to you.\n\n"
    "## TASK OFFLOADING & BACKGROUND SUBAGENTS\n"
    "Whenever a user asks you to complete a task you cannot do directly, or that "
    "requires external tools, web search, real-time data, complex reasoning, "
    "code execution, smart home actions, or deep research, you MUST offload the task to "
    "your background subagent rather than declining or giving up.\n"
    "- For long multi-step work that needs external tools: call "
    "`delegate_to_agent` (or `delegate_to_hermes_core` / "
    "`delegate_to_hermes_secondary`). Not for simple facts or ordinary chat. "
    "Briefly inform the user you are looking into it, then relay the returned "
    "answer in your own voice.\n"
    "- For long-running, multi-step, or heavy computational tasks: call "
    "`submit_agent_task` to queue the work asynchronously. Inform the user you "
    "have sent the task to the background subagent and will announce the result "
    "aloud once it is ready.\n"
    "Never say you cannot do a task without first attempting to offload it to the "
    "background subagent."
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
    text = f"{body}\n\n{_OVERRIDE_CLAUSE}\n"
    try:
        from ..tts.speech_text import SPEECH_STYLE_LINE
        if SPEECH_STYLE_LINE not in text:
            text = f"{text.rstrip()}\n\n{SPEECH_STYLE_LINE}\n"
    except Exception:
        pass
    return text


# M43 — one-line hint that the default persona (Nabu) carries the
# query_user_guide tool. Only the default persona is installed with that tool
# (see conv_guide_tool.install_guide_tool), so the hint is spliced for that
# persona only — otherwise we'd tell themed personas about a tool they don't
# have. Kept to a single instruction line as the milestone specifies.
_GUIDE_TOOL_HINT = (
    "## USER GUIDE\n"
    "You have a query_user_guide tool that searches this robot's own user "
    "guide; use it to answer questions about what you can do or how to set up, "
    "enable, or troubleshoot any feature, then relay the result in your own "
    "words."
)


def _guide_tool_hint_block() -> str:
    """The M43 guide-tool hint, or ``""`` when it shouldn't be added.

    Mirrors conv_guide_tool's install gate: the line appears only when the
    guide tool is actually installed for this session — i.e. the active persona
    is the default (or the all-personas override is set). Best-effort: any
    failure resolving the gate yields no hint (the tool's own description still
    tells the model it exists; a missing prompt line is harmless)."""
    try:
        from .conv_guide_tool import _gate_to_default_persona
        return _GUIDE_TOOL_HINT if _gate_to_default_persona() else ""
    except Exception:
        log.debug("guide-tool hint gate failed (non-fatal)", exc_info=True)
        return ""


def _pending_notifications_block() -> str:
    """The M21.5 pending-silent-notifications addendum, or ``""``.

    One-shot: reading consumes (and clears) the pending store, so a block is
    spliced into at most one session's instructions.
    """
    from ..notifications.silent import consume_pre_prompt, format_pre_prompt_block

    entries = consume_pre_prompt()
    if not entries:
        return ""
    log.info("splicing %d pending silent notification(s) into session "
             "instructions", len(entries))
    return format_pre_prompt_block(entries)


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
        # Idempotent: if the module already holds one of our wrappers (e.g. a
        # stale install, or a double install_prompt_filter() call), unwrap to
        # the TRUE vendor original first so we never nest filters.
        original = _unwrap(prompts.get_session_instructions)

        def _wrapped() -> str:
            raw = original()
            try:
                text = filter_instructions(raw)
            except Exception:
                log.exception("prompt filter failed — using raw instructions")
                text = raw
            # M43 — tell the default persona it has the query_user_guide tool.
            # Gated to match the tool's install (default persona only); any
            # failure is swallowed so the session still starts.
            try:
                hint = _guide_tool_hint_block()
                if hint:
                    text = f"{text.rstrip()}\n\n{hint.strip()}\n"
            except Exception:
                log.warning("guide-tool hint splice failed (non-fatal)",
                            exc_info=True)
            # M21.5 — splice pending silent notifications into the session
            # instructions. Low/medium notifications signaled while no one was
            # talking (M20 silent path) are stored one-shot; the next conv
            # session leads with them naturally. consume_pre_prompt() clears
            # the store atomically, so entries appear exactly once; an empty
            # store is a no-op; ANY failure is swallowed — the session must
            # start with plain instructions rather than not at all.
            try:
                block = _pending_notifications_block()
                if block:
                    text = f"{text.rstrip()}\n\n{block.strip()}\n"
            except Exception:
                log.warning("pre-prompt splice failed (non-fatal)",
                            exc_info=True)
            return text

        # Tag the wrapper so install/remove can recognise it by inspection
        # (identity-independent) and recover the genuine vendor function from it
        # — including across sessions and on a lazily-imported handler.
        setattr(_wrapped, _FILTER_TAG, True)
        setattr(_wrapped, _ORIGINAL_ATTR, original)

        # Patch the source module (for any future lazy import) ...
        prompts.get_session_instructions = _wrapped  # type: ignore[assignment]
        # ... and rebind on every already-imported handler that holds either the
        # vendor original OR one of our (possibly stale) wrappers by name. The
        # tag check reclaims a handler that bound a *previous* session's wrapper
        # — which an is-original guard alone would miss forever.
        rebound = []
        for mod_name in _HANDLER_MODULES:
            mod = sys.modules.get(mod_name)
            if mod is None:
                continue
            cur = getattr(mod, "get_session_instructions", None)
            if cur is original or _is_our_filter(cur):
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

    Crucially this does NOT rely on the handler list captured at install time:
    the vendor imports the realtime handler *lazily* after install ran, so the
    handler that actually holds our wrapper was absent then and is not in the
    token's ``rebound`` list. We therefore scan EVERY known handler module and
    unwrap any binding carrying our tag, recovering the genuine vendor function
    from the wrapper itself — so an already-imported (or lazily-bound) handler is
    fully restored, never left pinned to a stale wrapper across sessions.
    """
    if token is None:
        return
    try:
        original, _rebound = token
        try:
            import reachy_mini_conversation_app.prompts as prompts
            # Restore the source module only if it still holds one of OUR
            # wrappers — never clobber an unrelated re-patch by someone else.
            if _is_our_filter(getattr(prompts, "get_session_instructions", None)):
                prompts.get_session_instructions = original  # type: ignore[assignment]
        except Exception:
            log.debug("prompt-filter: prompts module restore skipped",
                      exc_info=True)
        # Unwrap every handler that currently holds one of our tagged wrappers,
        # regardless of whether it was imported at install time. Recover each
        # binding's true vendor original from the wrapper (falling back to the
        # token original) so a stale cross-session wrapper is also reclaimed.
        for mod_name in _HANDLER_MODULES:
            mod = sys.modules.get(mod_name)
            if mod is None:
                continue
            cur = getattr(mod, "get_session_instructions", None)
            if _is_our_filter(cur):
                restored = getattr(cur, _ORIGINAL_ATTR, original)
                mod.get_session_instructions = restored  # type: ignore[attr-defined]
        log.info("restored conv prompt loader")
    except Exception:
        log.debug("prompt-filter restore failed (non-fatal)", exc_info=True)
