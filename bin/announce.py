#!/usr/bin/env python3
"""Enqueue a "wake + motion + announce + sleep" desire on the queue.

**M1.7 broker pattern**: this script does NOT open ReachyMini. It only writes
to the desires queue. The subconscious is the single motor-owner; if it is
not running, the announce will queue and play when it next starts. That is a
feature, not a bug — it prevents the 2026-05-16 dual-motor-owner incident.

Modes:
  --message TEXT     Custom announcement.
  --idle             Announce current 🔨 milestone from STATUS.md.
"""

from __future__ import annotations

import argparse
import logging
import os
import random
import re
import sys
import time
from pathlib import Path

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s announce | %(message)s",
)
log = logging.getLogger("announce")

REPO = Path(__file__).resolve().parent.parent
STATUS = REPO / "STATUS.md"
MARKER_DIR = Path("/tmp/announce")
MARKER = MARKER_DIR / "last.ts"


def current_milestone_from_status() -> str:
    if not STATUS.exists():
        return "an unknown milestone"
    for line in STATUS.read_text().splitlines():
        if "🔨" not in line:
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) >= 4:
            mid = re.sub(r"\*\*", "", cells[0])
            title = re.sub(r"\*\*", "", cells[2])
            return f"{mid}: {title}"
    return "the next milestone"


def pick_random_pair() -> tuple[str, str]:
    """Random emotion + dance from the live registries."""
    from reachy_subconscious_expression_app.expression.primitives import default_registry

    reg = default_registry()
    emos = list(reg.emotions())
    dances = list(reg.dances())
    if not emos or not dances:
        # Conservative fallback if libraries unavailable.
        return ("welcoming1", "simple_nod")
    return (random.choice(emos), random.choice(dances))


def run(message: str) -> int:
    from reachy_subconscious_expression_app.core.queue import DesiresQueue
    from reachy_subconscious_expression_app.core.schema import MotionDesire

    emotion, dance = pick_random_pair()
    log.info("announce: emotion=%r dance=%r msg=%r", emotion, dance, message)

    queue = DesiresQueue()
    # First desire plays the emotion + speaks. Second plays the dance.
    # Subconscious processes them in FIFO order.
    d_emo = MotionDesire(
        source="reaction",
        intent="greet",
        primitives=[emotion],
        intensity=0.6,
        announce_text=message,
    )
    d_dance = MotionDesire(
        source="reaction",
        intent="amused",
        primitives=[dance],
        intensity=0.5,
    )
    queue.enqueue(d_emo)
    queue.enqueue(d_dance)
    log.info("announce: enqueued 2 desires (text on the first)")

    MARKER_DIR.mkdir(parents=True, exist_ok=True)
    MARKER.write_text(f"{time.time()}\n{message}\n")
    log.info("announce: marker written")
    return 0


def main() -> int:
    p = argparse.ArgumentParser()
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--message", help="What the bot should say (kept short).")
    g.add_argument("--idle", action="store_true",
                   help="Announce current 🔨 milestone from STATUS.md.")
    args = p.parse_args()

    if args.idle:
        mile = current_milestone_from_status()
        msg = f"Still working on {mile}."
    else:
        msg = args.message
    return run(msg)


if __name__ == "__main__":
    sys.exit(main())
