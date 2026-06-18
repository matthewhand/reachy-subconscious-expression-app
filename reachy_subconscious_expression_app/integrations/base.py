"""The :class:`Integration` ABC — the contract every integration implements.

Modelled on the routing-board rows: ``status()`` returns the same shape the
WebUI uses to render a severity badge (configured / enabled / healthy +
human-readable detail). The lifecycle is:

    is_configured()  -> are the required secrets/config present?
    is_enabled()     -> has the operator turned the toggle on?
    on_event(event)  -> the timeline hook; called per NEW categorised event
                        when the integration is BOTH configured AND enabled.

``on_event`` is best-effort and MUST NOT raise: the dispatcher wraps it in
try/except as a backstop, but a well-behaved integration swallows and logs its
own errors so a single bad post can't wedge the poller for the others.
"""

from __future__ import annotations

import abc
from typing import Any


class Integration(abc.ABC):
    """One outbound bridge from the categorisation ring to an external service.

    Subclasses provide :attr:`key` / :attr:`display_name` and implement the
    five lifecycle methods. The base class supplies a :meth:`status` default
    that derives the badge payload from the three predicates so most
    integrations don't reimplement it.
    """

    #: Stable machine identifier (``slack``, ``discord``, …). Used in URLs,
    #: testids and the registry; must be a short lowercase slug.
    key: str = ""

    #: Human-readable name shown in the tab header / badge.
    display_name: str = ""

    #: M96 — which TYPED event streams this integration consumes. The dispatcher
    #: fans an event to an integration only when the event's ``type`` is in this
    #: tuple. Default ``("categorisation",)`` keeps every pre-M96 integration on
    #: the categorisation ring byte-for-byte; a detection-handling integration
    #: (e.g. FTP frame upload) sets ``("detection",)``.
    event_types: tuple[str, ...] = ("categorisation",)

    def handles(self, event_type: str) -> bool:
        """Whether this integration consumes ``event_type`` (default-safe: an
        untyped/None event is treated as 'categorisation' for back-compat)."""
        return (event_type or "categorisation") in self.event_types

    # -- lifecycle predicates ------------------------------------------------

    @abc.abstractmethod
    def is_configured(self) -> bool:
        """Whether the required secrets/config are present (e.g. token +
        channel for Slack). Independent of the enable toggle."""

    @abc.abstractmethod
    def is_enabled(self) -> bool:
        """Whether the operator has turned this integration ON."""

    @abc.abstractmethod
    def set_enabled(self, enabled: bool) -> None:
        """Persist the enable toggle. Best-effort; never raises into a route."""

    # -- health / status -----------------------------------------------------

    def is_healthy(self) -> bool:
        """Whether the integration is in a usable state. Default: configured.

        Override for integrations that can be configured-but-broken (e.g. a
        token that fails an auth probe). The default treats "configured" as
        "healthy" because most integrations can't be probed without spending a
        real API call we don't want to make on every page render.
        """
        return self.is_configured()

    def status(self) -> dict[str, Any]:
        """The routing-board-style row the WebUI renders as a severity badge.

        ``severity`` maps directly to the badge colour:
          * ``"not-configured"`` (grey)  — nothing set up yet
          * ``"ready"``          (green)  — configured, enabled, healthy
          * ``"unusable"``       (red)    — configured but broken / mis-set
          * ``"idle"``           (grey)   — configured + healthy but toggle off
        """
        configured = bool(self.is_configured())
        enabled = bool(self.is_enabled())
        healthy = bool(self.is_healthy()) if configured else False

        if not configured:
            severity = "not-configured"
            detail = "Not configured"
        elif not healthy:
            severity = "unusable"
            detail = "Configured but not usable"
        elif not enabled:
            severity = "idle"
            detail = "Ready (disabled)"
        else:
            severity = "ready"
            detail = "Enabled"

        return {
            "key": self.key,
            "display_name": self.display_name,
            "configured": configured,
            "enabled": enabled,
            "healthy": healthy,
            "severity": severity,
            "detail": detail,
        }

    # -- the timeline hook ---------------------------------------------------

    @abc.abstractmethod
    def on_event(self, event: dict) -> None:
        """Handle one NEW categorised event from the ring.

        Called by the dispatcher only when the integration is both configured
        and enabled. ``event`` is a transcript event dict (see
        ``live_contracts.append_transcript_event``): keys include ``text``,
        ``role``, ``intent``, ``primitives``, ``intensity``, ``ts``.

        MUST be best-effort: swallow and log all failures; never raise.
        """
