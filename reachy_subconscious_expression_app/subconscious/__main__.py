"""Run the subconscious service:  python -m reachy_subconscious_expression_app.subconscious."""

from __future__ import annotations

import logging
import sys

from .service import SubconsciousService, _install_sigterm_handler


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s | %(message)s",
    )
    svc = SubconsciousService()
    _install_sigterm_handler(svc)
    return svc.run()


if __name__ == "__main__":
    sys.exit(main())
