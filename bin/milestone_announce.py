#!/usr/bin/env python3
"""Fire a single 3-voice broadcast for a milestone completion.

Triggered manually (or from a commit hook) when a milestone lands. Not a
daemon — runs once, queues 3 desires, exits. The subconscious plays them.

Usage:
    python bin/milestone_announce.py M22.7
    python bin/milestone_announce.py M22.7 --dry-run

The 3 beats:
    1. NEWS  voice — "<id> is complete: <title>." (recent voice pool)
    2. DEV   voice — first sentence of the milestone's narrative script
    3. PHIL  voice — proud-mood aphorism
"""

from __future__ import annotations

import argparse
import logging
import random
import re
import sys
from pathlib import Path

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s milestone | %(message)s",
)
log = logging.getLogger("milestone")


def _spell_id(mid: str) -> str:
    """'M22.7' → 'M twenty two point seven' for piper."""
    parts = mid[1:].split(".")
    WORDS = {0:"zero",1:"one",2:"two",3:"three",4:"four",5:"five",6:"six",7:"seven",
             8:"eight",9:"nine",10:"ten",11:"eleven",12:"twelve",13:"thirteen",
             14:"fourteen",15:"fifteen",16:"sixteen",17:"seventeen",18:"eighteen",
             19:"nineteen",20:"twenty",30:"thirty"}
    def s(n: int) -> str:
        if n in WORDS: return WORDS[n]
        if 20 <= n < 30: return "twenty " + WORDS[n - 20]
        if 30 <= n < 40: return "thirty " + WORDS[n - 30]
        return str(n)
    out = "M " + s(int(parts[0]))
    if len(parts) > 1:
        out += " point " + s(int(parts[1]))
    return out


def _title_for(mid: str) -> str:
    """Look up the milestone's title from STATUS.md."""
    repo = Path(__file__).resolve().parent.parent
    status = repo / "STATUS.md"
    if not status.exists():
        return "a milestone"
    for line in status.read_text().splitlines():
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = [re.sub(r"\*\*", "", c).strip() for c in line.strip("|").split("|")]
        if len(cells) >= 3 and cells[0] == mid:
            return cells[2]
    return "a milestone"


def _silence_file_path() -> Path:
    """M51 — operator's milestone-announce silence window survives Pi reboots
    now (XDG state dir). Falls back to ``REACHY_NOTIFY_SILENCE_UNTIL_FILE`` env
    when set so tests / advanced ops can still redirect."""
    import os
    override = os.environ.get("REACHY_NOTIFY_SILENCE_UNTIL_FILE")
    if override:
        return Path(override)
    try:
        from reachy_subconscious_expression_app.core.state_paths import state_dir
        return state_dir() / "notify-silence-until"
    except Exception:
        # Defensive: the announcer script must keep working even if the
        # main package isn't importable in the runtime env.
        return Path("/tmp/reachy-notify-silence-until")


SILENCE_FILE = _silence_file_path()


def _silenced() -> tuple[bool, str]:
    """If a future epoch timestamp is written in SILENCE_FILE, suppress announces."""
    if not SILENCE_FILE.exists():
        return False, ""
    try:
        until = int(SILENCE_FILE.read_text().strip().split()[0])
    except Exception:
        return False, ""
    import time as _t
    now = int(_t.time())
    if until > now:
        from datetime import datetime
        remaining_h = (until - now) / 3600.0
        return True, f"until {datetime.fromtimestamp(until):%Y-%m-%d %H:%M} (~{remaining_h:.1f}h)"
    return False, ""


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("milestone", help="e.g. M22.7")
    p.add_argument("--dry-run", action="store_true", help="print intended desires, don't enqueue")
    p.add_argument("--force", action="store_true", help="ignore silence window")
    args = p.parse_args()

    silenced, until = _silenced()
    if silenced and not args.force:
        log.info("notifications silenced (%s); skipping announce for %s", until, args.milestone)
        return 0

    mid = args.milestone.strip()
    if not re.match(r"^M\d+(\.\d+)?$", mid):
        log.error("bad milestone id: %r", mid)
        return 2

    title = _title_for(mid)
    spoken_id = _spell_id(mid)

    from reachy_subconscious_expression_app.core.queue import DesiresQueue
    from reachy_subconscious_expression_app.core.schema import MotionDesire
    from reachy_subconscious_expression_app.narrator.scripts import script_for
    from reachy_subconscious_expression_app.narrator.broadcast import (
        NEWS_VOICES, DEV_VOICES, PHIL_VOICES, APHORISMS_BY_MOOD,
    )
    from reachy_subconscious_expression_app.expression.primitive_tags import MoodAxes
    from reachy_subconscious_expression_app.expression.primitives import default_registry

    news_voice = random.choice(NEWS_VOICES)
    dev_voice  = random.choice(DEV_VOICES)
    phil_voice = random.choice(PHIL_VOICES)

    news_text = f"{spoken_id} is complete: {title}."
    script = script_for(mid)
    dev_text = script[0] if script else f"{spoken_id} is in progress."
    phil_text = random.choice(APHORISMS_BY_MOOD["proud"])

    # Pick a celebratory primitive for the news beat from the "proud" mood pool.
    reg = default_registry()
    proud_pool = ["proud1", "yeah_nod", "success2", "chin_lead", "success1"]
    proud_pool = [n for n in proud_pool if n in reg.all()] or ["welcoming1"]
    news_primitive = random.choice(proud_pool)

    log.info("milestone=%s title=%r", mid, title)
    log.info("news  [%s, %s] = %r", news_voice, news_primitive, news_text)
    log.info("dev   [%s] = %r", dev_voice, dev_text[:80])
    log.info("phil  [%s] = %r", phil_voice, phil_text)

    if args.dry_run:
        log.info("(dry-run: not enqueuing)")
        return 0

    q = DesiresQueue()
    q.enqueue(MotionDesire(
        source="reaction", intent="alert", prosody="energetic", intensity=0.55,
        primitives=[news_primitive],
        announce_text=news_text,
        announce_engine="piper", announce_voice=news_voice,
    ))
    q.enqueue(MotionDesire(
        source="ambient", intent="answer", prosody="serious", intensity=0.4,
        primitives=["thoughtful1"],
        announce_text=dev_text,
        announce_engine="piper", announce_voice=dev_voice,
    ))
    q.enqueue(MotionDesire(
        source="ambient", intent="curious", prosody="warm", intensity=0.3,
        primitives=["serenity1"],
        announce_text=phil_text,
        announce_engine="piper", announce_voice=phil_voice,
    ))
    log.info("3 desires enqueued; subconscious will play them sequentially")
    return 0


if __name__ == "__main__":
    sys.exit(main())
