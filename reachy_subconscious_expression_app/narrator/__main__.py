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

from ..core.ephemeral_paths import path_for
from ..core.queue import DesiresQueue
from ..core.schema import MotionDesire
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


STATE_FILE = path_for("narrator_state")
INTERVAL_S = float(os.environ.get("NARRATOR_INTERVAL_S", "120"))


# Mood → primitive pool via the M27 mood-axes + tag system. The narrator
# infers a discrete mood from STATUS.md, maps to a MoodAxes vector, then
# uses primitive_tags.pool_for_mood to get the categorised primitive pool.
import random

from ..expression.primitive_tags import MoodAxes, pool_for_mood

# Discrete-mood → mood-axes vectors for narrator broadcasts.
# Narrator still infers a discrete mood from STATUS.md (not the live M27
# singleton); this table is the intentional mapping for that path.
MOOD_TO_AXES: dict[str, MoodAxes] = {
    "focused":    MoodAxes(valence=+0.2, arousal=-0.1, engagement=0.7),
    "energized":  MoodAxes(valence=+0.6, arousal=+0.7, engagement=0.9),
    "reflective": MoodAxes(valence=-0.1, arousal=-0.3, engagement=0.5),
    "proud":      MoodAxes(valence=+0.7, arousal=+0.3, engagement=0.8),
}

# Dev + phil beats stay calmer (long monologues; dances would compete).
MOOD_TO_PRIMITIVE_DEV = {
    "focused":     "thoughtful1",
    "energized":   "curious1",
    "reflective":  "thoughtful2",
    "proud":       "helpful1",
}
PHIL_PRIMITIVE = "serenity1"


def pick_news_primitive(mood: str) -> str:
    axes = MOOD_TO_AXES.get(mood, MOOD_TO_AXES["focused"])
    pool = pool_for_mood(axes, top_n=3)
    if not pool:
        return "welcoming1"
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
    # #409 — these three narrator beats intentionally hard-pin engine="piper"
    # (narrator uses the piper news/dev/phil voices); they are NOT flipped to the
    # soft-prefer network-TTS path. Inventory: narrator/__main__.py only.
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
