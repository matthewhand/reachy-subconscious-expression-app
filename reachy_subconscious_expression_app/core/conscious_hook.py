"""ConsciousHook — pluggable base interface to the conversation thread."""

from __future__ import annotations

import logging

log = logging.getLogger("guardian")


class ConsciousHook:
    """Pluggable interface to the conscious thread (the conv app).

    Default impl is a no-op so guardian works during dev. Subclasses wire
    either systemd control or an in-process conversation loop here.
    """

    def start(self) -> None:
        log.info("conscious-hook start (no-op default)")

    def stop(self) -> None:
        log.info("conscious-hook stop (no-op default)")

    def is_active(self) -> bool:
        """True iff a conversation is currently running.

        M76: the guardian's inactivity timer uses this to AVOID auto-sleeping
        mid-chat — while the conversation owns the interaction, *it* decides
        when the chat is over, not the guardian's coarse 5-min idle proxy.
        The no-op default is always inactive (dev/bench + the ``noop``
        containment hook), so idle-sleep behaves exactly as before when no
        real conv is wired.
        """
        return False
