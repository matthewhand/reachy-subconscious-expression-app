"""Run guardian:  python -m reachy_subconscious_expression_app.guardian."""

from __future__ import annotations

import logging
import os
import signal
import sys

from .orchestrator import ConsciousHook, Guardian, SystemdConsciousHook

log = logging.getLogger("guardian")


def _build_conscious_hook() -> ConsciousHook:
    """Pick the conscious hook for production.

    Defaults to the real systemd hook so a wake-word actually starts the
    conversation service. Set ``REACHY_CONSCIOUS_HOOK=noop`` to run guardian
    standalone (motion/expression only, no conv app) — handy for bench tests.
    """
    choice = os.environ.get("REACHY_CONSCIOUS_HOOK", "systemd").strip().lower()
    if choice in ("noop", "none", "off"):
        log.info("conscious hook: no-op (REACHY_CONSCIOUS_HOOK=%s)", choice)
        return ConsciousHook()
    service = os.environ.get(
        "REACHY_CONV_SERVICE", "reachy-mini-conversation.service"
    )
    log.info("conscious hook: systemd (%s)", service)
    return SystemdConsciousHook(service_name=service)


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s | %(message)s",
    )
    g = Guardian(conscious=_build_conscious_hook())

    def _handler(signum, frame):
        logging.getLogger("guardian").info("got signal %s; stopping", signum)
        g.stop()
    signal.signal(signal.SIGTERM, _handler)
    signal.signal(signal.SIGINT, _handler)

    return g.run()


if __name__ == "__main__":
    sys.exit(main())
