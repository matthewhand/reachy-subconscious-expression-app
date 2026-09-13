"""Wake-word routing — the second collaborator extracted from ``Guardian``.

A wake fire has to be classified before it can be handled: the two *action*
words (help, guard) toggle a behaviour and never touch persona/conversation,
while every other word resolves to a *mode* (M64: ``expressive_chat`` or
``ha_assist``). That decision was an inline ``if/if/try`` chain buried in
``Guardian._on_wake_event``, interleaved with the per-wake housekeeping (ledger
write, sleep-sensitivity clear, idle reset) and the four handler dispatches.

This module lifts out the pure *decision* — ``model_name -> WakeRoute`` — so it
unit-tests without a Guardian or a listener, and ``_on_wake_event`` shrinks to
"housekeeping, then route, then dispatch to the matching handler". The handler
bodies (which DO need deep guardian state — persona switch, conv start, patrol
toggle) deliberately stay on the Guardian; only the routing leaves.

Mirrors the M64 precedence exactly: action words are checked FIRST (they never
reach mode resolution), then the mode map, with any mode-resolution surprise
falling back to ``expressive_chat`` so a wake is never lost.
"""

from __future__ import annotations

import logging

from ..wakewords import mode_map as wake_mode_map

log = logging.getLogger("wake_router")

# The four mutually-exclusive routes a wake fire resolves to. Strings (not an
# enum) to match the module's other small-vocabulary contracts (mode_map's
# MODE_*); the guardian dispatches on these.
ROUTE_HELP = "help"                       # the help action word — announce capabilities
ROUTE_GUARD = "guard"                     # the guard action word — toggle the patrol
ROUTE_HA_ASSIST = "ha_assist"             # mode ha_assist (M65 stub today)
ROUTE_IDLE = "idle"                       # energise/animate/listen, no conversation
ROUTE_EXPRESSIVE_CHAT = "expressive_chat"  # the historical persona-chat path


class WakeRouter:
    """Classify a wake-word fire into a :data:`ROUTE_*` (stateless, pure).

    ``help_model`` / ``guard_model`` are the two action-word names (injected so
    the router does not reach into ``capabilities``); ``mode_for`` is the
    mode-map resolver, injectable so tests need no mode file."""

    def __init__(self, *, help_model: str, guard_model: str,
                 mode_for=None) -> None:
        self._help_model = help_model
        self._guard_model = guard_model
        # None => resolve ``wake_mode_map.mode_for`` LIVE on each call, matching
        # the original orchestrator's per-call resolution (so a module-level
        # monkeypatch / a swapped mode file is honoured); tests inject a fake.
        self._mode_for = mode_for

    def route(self, model_name: str) -> str:
        """Return the :data:`ROUTE_*` for ``model_name``.

        Action words win first (they never reach mode resolution). Any failure
        resolving the mode falls back to ``expressive_chat`` so a wake is never
        swallowed."""
        model_name = wake_mode_map.normalize_wake_model(model_name)
        help_model = wake_mode_map.normalize_wake_model(self._help_model)
        guard_model = wake_mode_map.normalize_wake_model(self._guard_model)
        if model_name == help_model:
            return ROUTE_HELP
        if guard_model and model_name == guard_model:
            return ROUTE_GUARD
        mode_for = self._mode_for or wake_mode_map.mode_for
        try:
            mode = mode_for(model_name)
        except Exception:
            log.exception("wake mode resolution failed (model=%s) — "
                          "defaulting to expressive_chat", model_name)
            mode = wake_mode_map.MODE_EXPRESSIVE_CHAT
        if mode == wake_mode_map.MODE_HA_ASSIST:
            return ROUTE_HA_ASSIST
        if mode == wake_mode_map.MODE_IDLE:
            return ROUTE_IDLE
        return ROUTE_EXPRESSIVE_CHAT
