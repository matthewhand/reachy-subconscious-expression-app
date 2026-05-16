#!/usr/bin/env python3
"""Wake, express (random emotion), dance (random move), TTS-announce, sleep.

Two modes:
  --message TEXT     Custom announcement (e.g. "M2 complete: WebUI scaffolded").
  --idle             Announce idle reassurance: reads the current 🔨 milestone
                     from STATUS.md and says "still working on ..." instead.

Side effect: writes /tmp/announce/last.ts (mtime + text) so the idle watcher
can tell when the last announce happened and skip if recent.

Run:
    /venvs/apps_venv/bin/python bin/announce.py --message "M2 done"
"""

from __future__ import annotations

import argparse
import logging
import os
import random
import re
import subprocess
import sys
import tempfile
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
AUDIO_DEVICE = "plug:reachymini_audio_sink"
ESPEAK_WPM = 160


def current_milestone_from_status() -> str:
    """Find the 🔨 in-progress row of the canonical table; return '<id>: <one-line>'."""
    if not STATUS.exists():
        return "an unknown milestone"
    for line in STATUS.read_text().splitlines():
        # row format: | M2 | 🔨 | WebUI on stock conv app | FastAPI + HTMX ... |
        if "🔨" not in line:
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) >= 4:
            mid = re.sub(r"\*\*", "", cells[0])
            title = re.sub(r"\*\*", "", cells[2])
            return f"{mid}: {title}"
    return "the next milestone"


def pick_random_primitives() -> tuple[str, str]:
    """Random emotion + random dance from live registries."""
    from reachy_mini.motion.recorded_move import RecordedMoves
    from reachy_mini_dances_library.collection.dance import AVAILABLE_MOVES

    emotions = RecordedMoves("pollen-robotics/reachy-mini-emotions-library").list_moves()
    return random.choice(emotions), random.choice(list(AVAILABLE_MOVES.keys()))


def tts_to_speaker(text: str) -> None:
    """espeak → wav → aplay via plug:reachymini_audio_sink."""
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as t:
        wav = t.name
    synth = subprocess.run(
        ["espeak", "-s", str(ESPEAK_WPM), "-w", wav, text],
        capture_output=True, text=True,
    )
    if synth.returncode != 0:
        log.warning("espeak failed rc=%s: %s", synth.returncode, synth.stderr[:200])
        return
    play = subprocess.run(
        ["aplay", "-q", "-D", AUDIO_DEVICE, wav],
        capture_output=True, text=True,
    )
    if play.returncode != 0:
        log.warning("aplay failed rc=%s: %s", play.returncode, play.stderr[:200])


def run(message: str) -> int:
    """Wake → emotion → dance → TTS → sleep, then update marker."""
    emotion, dance = pick_random_primitives()
    log.info("announce: emotion=%r dance=%r msg=%r", emotion, dance, message)

    from reachy_mini import ReachyMini
    from reachy_mini.motion.recorded_move import RecordedMoves
    from reachy_mini_conversation_app.dance_emotion_moves import DanceQueueMove

    moves = RecordedMoves("pollen-robotics/reachy-mini-emotions-library")

    try:
        with ReachyMini() as reachy:
            reachy.enable_motors()
            reachy.wake_up()
            reachy.play_move(moves.get(emotion))
            reachy.play_move(DanceQueueMove(dance))
            tts_to_speaker(message)
            reachy.goto_sleep()
            reachy.disable_motors()
    except Exception as e:
        log.exception("announce failed: %s", e)
        return 2

    MARKER_DIR.mkdir(parents=True, exist_ok=True)
    MARKER.write_text(f"{time.time()}\n{message}\n")
    log.info("announce done")
    return 0


def main() -> int:
    p = argparse.ArgumentParser()
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--message", help="What the bot should say (kept short).")
    g.add_argument("--idle", action="store_true",
                   help="Idle reassurance: announce current 🔨 milestone from STATUS.md.")
    args = p.parse_args()

    if args.idle:
        mile = current_milestone_from_status()
        msg = f"Still working on {mile}."
    else:
        msg = args.message
    return run(msg)


if __name__ == "__main__":
    sys.exit(main())
