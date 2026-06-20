"""ConsciousHook — pluggable interface to the conversation thread.

S3 split: extracted verbatim from orchestrator.py (PURE re-org, ZERO
behaviour change). orchestrator.py re-exports both names so all existing
import paths (``guardian.orchestrator.ConsciousHook``) remain valid.
"""

from __future__ import annotations

import logging
import subprocess

log = logging.getLogger("guardian")


class ConsciousHook:
    """Pluggable interface to the conscious thread (the conv app).

    Default impl is a no-op so guardian works during dev. M11 will subclass to
    wire `systemctl start/stop reachy-mini-conversation` here.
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


class SystemdConsciousHook(ConsciousHook):
    """M11 will use this to actually start/stop the conv service."""

    def __init__(self, service_name: str = "reachy-mini-conversation.service") -> None:
        self.service = service_name

    def start(self) -> None:
        try:
            subprocess.run(["sudo", "-n", "systemctl", "start", self.service],
                           check=False, capture_output=True, timeout=10)
            log.info("conscious systemd start: %s", self.service)
        except Exception:
            log.exception("conscious systemd start failed")

    def stop(self) -> None:
        try:
            subprocess.run(["sudo", "-n", "systemctl", "stop", self.service],
                           check=False, capture_output=True, timeout=10)
            log.info("conscious systemd stop: %s", self.service)
        except Exception:
            log.exception("conscious systemd stop failed")

    def is_active(self) -> bool:
        """M76: conversation is live iff the conv unit is ``active``.

        ``systemctl is-active`` is the source of truth — no dependency on the
        (currently unwired) conv-alive heartbeat / transcript contracts. No
        sudo needed for a read. Any failure (timeout, systemctl missing) →
        treat as inactive so a probe glitch can never PIN the robot awake
        forever; worst case we fall back to the plain idle-sleep timer.
        """
        try:
            r = subprocess.run(["systemctl", "is-active", self.service],
                               capture_output=True, text=True, timeout=5)
            return r.stdout.strip() == "active"
        except Exception:
            log.debug("conscious is_active probe failed; assuming inactive",
                      exc_info=True)
            return False
