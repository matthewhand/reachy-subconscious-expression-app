"""Run guardian:  python -m reachy_subconscious_expression_app.guardian."""

from __future__ import annotations

import logging
import signal
import sys

from .orchestrator import Guardian


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s | %(message)s",
    )
    g = Guardian()

    def _handler(signum, frame):
        logging.getLogger("guardian").info("got signal %s; stopping", signum)
        g.stop()
    signal.signal(signal.SIGTERM, _handler)
    signal.signal(signal.SIGINT, _handler)

    return g.run()


if __name__ == "__main__":
    sys.exit(main())
