"""Narrator daemon — every NARRATOR_INTERVAL_S, emit a 3-voice broadcast.

  beat 1 (news)   — recent ✅ milestones + next in progress
  beat 2 (dev)    — walks current milestone with depth-progressed detail
  beat 3 (phil)   — short aphorism matching the inferred mood

Each beat is enqueued as a MotionDesire with announce_text + announce_voice.
Voices rotate within each role pool so the broadcast feels varied.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import sys
import time
from pathlib import Path

from ..queue import DesiresQueue
from ..schema import MotionDesire
from .broadcast import (
    build_dev_beat,
    build_news_beat,
    build_phil_beat,
    mood_from_status,
    parse_status,
    pick_voice,
)


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s narrator | %(message)s",
)
log = logging.getLogger("narrator")


STATE_FILE = Path(os.environ.get(
    "NARRATOR_STATE_FILE", "/tmp/reachy-narrator-state.json"
))
INTERVAL_S = float(os.environ.get("NARRATOR_INTERVAL_S", "120"))


# Mood → pool of primitives for the news beat. Each pool now mixes EMOTIONS
# (which carry audio: laughs, sighs) with DANCES (procedural head motion).
# The news beat is the energetic one, so it picks across both kinds.
import random

MOOD_TO_PRIMITIVE_NEWS = {
    "focused":     ["welcoming1", "simple_nod", "uh_huh_tilt", "helpful1"],
    "energized":   ["enthusiastic2", "headbanger_combo", "dance1", "groovy_sway_and_roll"],
    "reflective":  ["thoughtful1", "pendulum_swing", "side_glance_flick"],
    "proud":       ["proud1", "yeah_nod", "success2", "chin_lead"],
}
# Dev + phil beats stay calmer (long monologues; dancing would compete).
MOOD_TO_PRIMITIVE_DEV = {
    "focused":     "thoughtful1",
    "energized":   "curious1",
    "reflective":  "thoughtful2",
    "proud":       "helpful1",
}
PHIL_PRIMITIVE = "serenity1"


def pick_news_primitive(mood: str) -> str:
    pool = MOOD_TO_PRIMITIVE_NEWS.get(mood) or MOOD_TO_PRIMITIVE_NEWS["focused"]
    return random.choice(pool)


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except Exception:
            log.warning("state file unreadable; resetting")
    return {}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2))


def tick() -> str:
    state = load_state()
    rows = parse_status()
    mood = mood_from_status(rows)
    log.info("tick: mood=%r rows=%d", mood, len(rows))

    # ---- beat 1: NEWS ----
    news_text = build_news_beat(rows)
    news_voice = pick_voice("news", exclude=state.get("last_news_voice"))
    state["last_news_voice"] = news_voice

    # ---- beat 2: DEV (with depth state) ----
    dev_text, dev_milestone, new_depth = build_dev_beat(state, rows)
    state["dev_milestone_id"] = dev_milestone
    state["dev_depth_idx"] = new_depth
    dev_voice = pick_voice("dev", exclude=state.get("last_dev_voice"))
    state["last_dev_voice"] = dev_voice

    # ---- beat 3: PHIL ----
    phil_text = build_phil_beat(mood)
    phil_voice = pick_voice("phil", exclude=state.get("last_phil_voice"))
    state["last_phil_voice"] = phil_voice

    q = DesiresQueue()
    q.enqueue(MotionDesire(
        source="reaction", intent="alert", prosody="energetic", intensity=0.45,
        primitives=[pick_news_primitive(mood)],
        announce_text=news_text,
        announce_engine="piper", announce_voice=news_voice,
    ))
    q.enqueue(MotionDesire(
        source="ambient", intent="answer", prosody="serious", intensity=0.35,
        primitives=[MOOD_TO_PRIMITIVE_DEV.get(mood, "thoughtful1")],
        announce_text=dev_text,
        announce_engine="piper", announce_voice=dev_voice,
    ))
    q.enqueue(MotionDesire(
        source="ambient", intent="curious", prosody="warm", intensity=0.25,
        primitives=[PHIL_PRIMITIVE],
        announce_text=phil_text,
        announce_engine="piper", announce_voice=phil_voice,
    ))

    state.setdefault("fire_count", 0)
    state["fire_count"] += 1
    state["last_fire_ts"] = time.time()
    save_state(state)
    return (
        f"mood={mood} "
        f"news[{news_voice}]={news_text[:50]!r} "
        f"dev[{dev_voice}, {dev_milestone}@d{new_depth-1}]={dev_text[:50]!r} "
        f"phil[{phil_voice}]={phil_text[:50]!r}"
    )


def main() -> int:
    stop = False
    def _sig(_signo, _frame):
        nonlocal stop
        stop = True
        log.info("got signal; stopping")
    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)

    log.info("narrator (3-voice broadcast) starting (interval=%.0fs)", INTERVAL_S)
    while not stop:
        try:
            line = tick()
            log.info(line)
        except Exception:
            log.exception("tick failed; continuing")
        slept = 0.0
        while not stop and slept < INTERVAL_S:
            time.sleep(min(2.0, INTERVAL_S - slept))
            slept += 2.0
    log.info("narrator stopped cleanly")
    return 0


if __name__ == "__main__":
    sys.exit(main())
