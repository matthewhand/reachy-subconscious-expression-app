"""Give the conversation model a ``describe_current_expression`` tool (M60).

The realtime conv model talks, but it has no idea what its own BODY is doing:
since M79 stripped the motion tools, all body language comes from the
subconscious (transcript-driven chooser, mood engine, notification intros) in
a *separate process*. So when a user asks "what was that dance?" or "how are
you feeling right now?" the model can only guess — it never sees the desires
queue, the motor controller, or the live mood.

M60 closes that gap READ-ONLY: one new conv tool whose handler reads the
already-published file-backed contracts (the exact same read-side the WebUI's
Signals tab uses) and returns a compact structured snapshot the model can
narrate:

  * ``live_contracts.read_guardian_state``  — lifecycle state (M8 names),
    wake-word armed, guard mode (M86).
  * ``subconscious.motor_state.read_state`` — current primitive name + kind,
    remaining play time (derived from started_at/duration_s exactly like
    ``signals_snapshot``; CLOCK_MONOTONIC is system-wide on Linux so the
    cross-process subtraction is sound), motors-at-rest, queue depth.
  * ``recency.default_store().snapshot``    — the most recently FIRED
    primitive (name + kind + age), which still answers "what was that move?"
    after the motor state has gone idle.
  * ``mood_state.default_state().snapshot`` — live (valence, arousal,
    engagement) + the M27 top mood categories.
  * ``live_contracts.read_transcript_events`` — the newest event carrying an
    LLM categorisation (intent / primitives / intensity).

Every field degrades gracefully: an absent/corrupt contract (service off,
file not written yet) collapses that block to the string ``"unknown"`` —
the handler NEVER raises into conv's tool dispatch. No motor access, no
writes, no new endpoints.

Installed at the same loose seam as M79 (strip), M81 (``go_to_sleep``), M83
(``delegate_to_agent``) and M88 (``camera``): inject into conv's two registry
globals for the session and restore them after — never editing the vendor
package.

  * ``ALL_TOOLS`` — what ``_dispatch_tool_call`` looks up to execute.
  * ``ALL_TOOL_SPECS`` — what ``get_tool_specs()`` advertises to the model.

The tool imports cleanly without the conv app installed and is unit-testable
against a fake ``core_tools`` and tmp contract files (all the default readers
resolve their paths through the env-overridable accessors at call time).
"""

from __future__ import annotations

import logging
import time
from typing import Any, Callable, Dict, Optional

log = logging.getLogger("conscious.conv_introspection")

INTROSPECTION_TOOL_NAME = "describe_current_expression"

#: Sentinel for "this contract wasn't readable right now".
UNKNOWN = "unknown"

_DESCRIPTION = (
    "Look up what your body is actually doing and feeling right now. Returns "
    "your current lifecycle state, the dance or emotion move you are playing "
    "(with seconds remaining) or most recently played, your live mood "
    "(valence/arousal/engagement and mood words), and the last thing your "
    "subconscious categorised from the conversation. Call this whenever the "
    "user asks what you are doing, what that movement or dance was, how you "
    "are feeling, why you moved like that, or anything about your current "
    "expression — then answer in your own words from the returned facts. "
    "Read-only: it never moves anything."
)

_PARAMETERS_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {},
    "required": [],
}


# ---- default contract readers --------------------------------------------
#
# Each returns the raw contract data or ``None`` — never raises. All paths
# resolve through the env-overridable accessors at call time, so tests can
# redirect them with REACHY_*_FILE without touching the live /tmp contracts.


def _default_guardian_reader() -> Optional[Dict[str, Any]]:
    """Guardian lifecycle contract (live_contracts.read_guardian_state)."""
    try:
        from ..core import live_contracts
        return live_contracts.read_guardian_state()
    except Exception:
        log.debug("introspection: guardian-state read failed", exc_info=True)
        return None


def _default_motor_reader() -> Optional[Dict[str, Any]]:
    """Motor-controller contract (M36, subconscious.motor_state.read_state)."""
    try:
        from ..subconscious import motor_state
        return motor_state.read_state()
    except Exception:
        log.debug("introspection: motor-state read failed", exc_info=True)
        return None


def _default_last_played_reader() -> Optional[Dict[str, Any]]:
    """Most recently FIRED primitive from the M66 recency store.

    The recency snapshot has one entry per (kind, name) with the age of its
    newest fire — the entry with the smallest ``last_fired_ago_s`` is the
    last primitive the executor actually played, surviving past the moment
    motor_state goes back to idle.
    """
    try:
        from ..expression.recency import default_store
        entries = default_store().snapshot().get("entries") or []
        candidates = [
            e for e in entries
            if isinstance(e, dict)
            and isinstance(e.get("last_fired_ago_s"), (int, float))
        ]
        if not candidates:
            return None
        newest = min(candidates, key=lambda e: e["last_fired_ago_s"])
        return {
            "name": newest.get("name"),
            "kind": newest.get("kind"),
            "ago_s": round(float(newest["last_fired_ago_s"]), 1),
        }
    except Exception:
        log.debug("introspection: recency read failed", exc_info=True)
        return None


def _default_mood_reader() -> Optional[Dict[str, Any]]:
    """Live M27 mood axes + top mood-category words (best-effort)."""
    try:
        from ..expression.mood_state import default_state
        mood = default_state().snapshot()
        block: Dict[str, Any] = {
            "valence": round(mood.valence, 3),
            "arousal": round(mood.arousal, 3),
            "engagement": round(mood.engagement, 3),
        }
        try:
            from ..expression.primitive_tags import categories_for_mood
            block["top_categories"] = list(categories_for_mood(mood, top_n=3))
        except Exception:
            block["top_categories"] = []
        return block
    except Exception:
        log.debug("introspection: mood read failed", exc_info=True)
        return None


def _default_categorisation_reader() -> Optional[Dict[str, Any]]:
    """Newest transcript event that carries an LLM categorisation."""
    try:
        from ..core import live_contracts
        events = live_contracts.read_transcript_events(limit=50)
        for ev in reversed(events):
            if ev.get("intent") or ev.get("primitives"):
                return ev
        return None
    except Exception:
        log.debug("introspection: transcript read failed", exc_info=True)
        return None


# ---- block shapers ---------------------------------------------------------


def _guardian_block(raw: Any) -> Any:
    if not isinstance(raw, dict):
        return UNKNOWN
    return {
        "state": raw.get("state") or UNKNOWN,
        "wake_word_armed": raw.get("wake_word_armed", UNKNOWN),
        "guard_mode_engaged": raw.get("guard_mode_engaged", UNKNOWN),
    }


def _body_block(raw: Any) -> Any:
    if not isinstance(raw, dict):
        return UNKNOWN
    remaining: Optional[float] = None
    started_at = raw.get("started_at")
    duration_s = raw.get("duration_s")
    if started_at is not None and duration_s is not None:
        try:
            elapsed = max(0.0, time.monotonic() - float(started_at))
            remaining = round(max(0.0, float(duration_s) - elapsed), 2)
        except (TypeError, ValueError):
            remaining = None
    last_completed_ago: Optional[float] = None
    last_completed_at = raw.get("last_completed_at")
    if last_completed_at is not None:
        try:
            last_completed_ago = round(
                max(0.0, time.time() - float(last_completed_at)), 1)
        except (TypeError, ValueError):
            last_completed_ago = None
    return {
        "current_primitive": raw.get("current_primitive"),
        "kind": raw.get("kind"),
        "remaining_s": remaining,
        "motors_at_rest": raw.get("motors_at_rest", UNKNOWN),
        "queue_depth": raw.get("queue_depth", UNKNOWN),
        "last_completed_ago_s": last_completed_ago,
    }


def _categorisation_block(raw: Any) -> Any:
    if not isinstance(raw, dict):
        return UNKNOWN
    age: Optional[float] = None
    ts = raw.get("ts")
    if ts is not None:
        try:
            age = round(max(0.0, time.time() - float(ts)), 1)
        except (TypeError, ValueError):
            age = None
    heard = str(raw.get("text") or "").strip()
    return {
        "heard": heard[:160] or None,
        "intent": raw.get("intent"),
        "primitives": list(raw.get("primitives") or []),
        "intensity": raw.get("intensity"),
        "age_s": age,
    }


class DescribeExpressionTool:
    """A conv-compatible read-only introspection tool over the live contracts.

    Matches conv's ``Tool`` duck-type — an async ``__call__(deps, **kwargs)``
    returning a result dict, plus a ``spec()`` for the advertised tool list —
    without importing conv's abstract base, so this stays import-safe. The
    five contract readers are injectable for tests; each is called inside its
    own try so one bad reader degrades only its block, never the call.
    """

    name = INTROSPECTION_TOOL_NAME
    description = _DESCRIPTION
    parameters_schema = _PARAMETERS_SCHEMA

    def __init__(
        self,
        *,
        guardian_reader: Callable[[], Optional[Dict[str, Any]]] = _default_guardian_reader,
        motor_reader: Callable[[], Optional[Dict[str, Any]]] = _default_motor_reader,
        last_played_reader: Callable[[], Optional[Dict[str, Any]]] = _default_last_played_reader,
        mood_reader: Callable[[], Optional[Dict[str, Any]]] = _default_mood_reader,
        categorisation_reader: Callable[[], Optional[Dict[str, Any]]] = _default_categorisation_reader,
    ) -> None:
        self._guardian_reader = guardian_reader
        self._motor_reader = motor_reader
        self._last_played_reader = last_played_reader
        self._mood_reader = mood_reader
        self._categorisation_reader = categorisation_reader

    def spec(self) -> Dict[str, Any]:
        """Realtime function spec — mirrors conv ``Tool.spec()`` shape."""
        return {
            "type": "function",
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters_schema,
        }

    @staticmethod
    def _safe(reader: Callable[[], Optional[Dict[str, Any]]]) -> Optional[Dict[str, Any]]:
        """Call one reader; a raise degrades to None (block -> "unknown")."""
        try:
            return reader()
        except Exception:
            log.debug("introspection: reader %r raised", reader, exc_info=True)
            return None

    async def __call__(self, deps: Any = None, **kwargs: Any) -> Dict[str, Any]:
        mood = self._safe(self._mood_reader)
        last_played = self._safe(self._last_played_reader)
        result = {
            "status": "ok",
            "guardian": _guardian_block(self._safe(self._guardian_reader)),
            "body": _body_block(self._safe(self._motor_reader)),
            "last_played": last_played if isinstance(last_played, dict) else UNKNOWN,
            "mood": mood if isinstance(mood, dict) else UNKNOWN,
            "last_categorisation": _categorisation_block(
                self._safe(self._categorisation_reader)),
        }
        log.info(
            "describe_current_expression: guardian=%s primitive=%s",
            result["guardian"] if isinstance(result["guardian"], str)
            else result["guardian"].get("state"),
            result["body"] if isinstance(result["body"], str)
            else result["body"].get("current_primitive"),
        )
        return result


def install_introspection_tool(tool: DescribeExpressionTool | None = None):
    """Add the ``describe_current_expression`` tool to conv's registry.

    Returns an opaque restore token (the saved registry globals) for
    :func:`remove_introspection_tool`, or ``None`` if conv's tool module
    could not be imported (best-effort — must never block the conv loop).
    """
    try:
        import reachy_mini_conversation_app.tools.core_tools as core
    except Exception:
        log.debug("conv core_tools not importable — introspection-tool install "
                  "skipped", exc_info=True)
        return None
    try:
        tool = tool or DescribeExpressionTool()
        saved_tools = dict(core.ALL_TOOLS)
        saved_specs = list(core.ALL_TOOL_SPECS)
        core.ALL_TOOLS = {**core.ALL_TOOLS, INTROSPECTION_TOOL_NAME: tool}
        # Replace any stale spec of the same name, then append a fresh one.
        specs = [s for s in core.ALL_TOOL_SPECS
                 if s.get("name") != INTROSPECTION_TOOL_NAME]
        specs.append(tool.spec())
        core.ALL_TOOL_SPECS = specs
        log.info("installed conv describe_current_expression tool; tools now: %s",
                 sorted(core.ALL_TOOLS))
        return (saved_tools, saved_specs)
    except Exception:
        log.exception("introspection-tool install failed (non-fatal)")
        return None


def remove_introspection_tool(token) -> None:
    """Restore conv's registry from an :func:`install_introspection_tool` token.

    Safe with ``None``. Best-effort — failures are swallowed.
    """
    if token is None:
        return
    try:
        import reachy_mini_conversation_app.tools.core_tools as core
        saved_tools, saved_specs = token
        core.ALL_TOOLS = saved_tools
        core.ALL_TOOL_SPECS = saved_specs
        log.info("removed conv describe_current_expression tool")
    except Exception:
        log.debug("introspection-tool remove failed (non-fatal)", exc_info=True)
