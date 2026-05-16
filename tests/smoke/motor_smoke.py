"""Motor smoke test for the subconscious-expression-app.

Phases (incremental — pass --phase a|b|c):
  a) enable + express + sleep
  b) a + dance
  c) b + talk

Run from apps_venv:
    /venvs/apps_venv/bin/python tests/smoke/motor_smoke.py --phase a
"""

from __future__ import annotations

import argparse
import logging
import sys
import time

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(name)s | %(message)s",
)
log = logging.getLogger("smoke")


EMOTION = "welcoming1"
DANCE = "simple_nod"
TTS_PHRASE = "Hello, I am alive."


def phase_a(reachy) -> None:
    """enable + express + sleep."""
    log.info("phase a -- enable_motors()")
    reachy.enable_motors()
    log.info("phase a -- wake_up() gesture")
    reachy.wake_up()

    log.info("phase a -- play emotion %r", EMOTION)
    from reachy_mini.motion.recorded_move import RecordedMoves

    moves = RecordedMoves("pollen-robotics/reachy-mini-emotions-library")
    move = moves.get(EMOTION)
    reachy.play_move(move)
    log.info("phase a -- emotion done")

    log.info("phase a -- goto_sleep() gesture")
    reachy.goto_sleep()
    log.info("phase a -- disable_motors()")
    reachy.disable_motors()


def phase_b(reachy) -> None:
    """+ dance."""
    phase_a_partial_up(reachy)

    log.info("phase b -- play dance %r", DANCE)
    from reachy_mini_dances_library.collection.dance import AVAILABLE_MOVES
    from reachy_mini_conversation_app.dance_emotion_moves import DanceQueueMove

    if DANCE not in AVAILABLE_MOVES:
        raise SystemExit(f"dance {DANCE!r} not in registry: {list(AVAILABLE_MOVES)[:5]}")
    dance_move_obj = DanceQueueMove(DANCE)
    reachy.play_move(dance_move_obj)
    log.info("phase b -- dance done")

    log.info("phase b -- goto_sleep() + disable_motors()")
    reachy.goto_sleep()
    reachy.disable_motors()


def phase_a_partial_up(reachy) -> None:
    """Energize + play emotion, but don't sleep yet (for use by b and c)."""
    log.info("phase up -- enable + wake_up + emotion")
    reachy.enable_motors()
    reachy.wake_up()

    from reachy_mini.motion.recorded_move import RecordedMoves

    moves = RecordedMoves("pollen-robotics/reachy-mini-emotions-library")
    reachy.play_move(moves.get(EMOTION))


def phase_c(reachy) -> None:
    """+ talk."""
    phase_a_partial_up(reachy)

    log.info("phase c -- play dance %r", DANCE)
    from reachy_mini_dances_library.collection.dance import AVAILABLE_MOVES
    from reachy_mini_conversation_app.dance_emotion_moves import DanceQueueMove

    reachy.play_move(DanceQueueMove(DANCE))

    log.info("phase c -- TTS %r via local espeak -> %s",
             TTS_PHRASE, "plug:reachymini_audio_sink")
    import subprocess
    import tempfile

    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
        wav = tmp.name
    synth = subprocess.run(
        ["espeak", "-s", "150", "-w", wav, TTS_PHRASE],
        capture_output=True, text=True,
    )
    if synth.returncode != 0:
        log.warning("espeak synth rc=%s stderr=%r", synth.returncode, synth.stderr[:200])
        return
    play = subprocess.run(
        ["aplay", "-q", "-D", "plug:reachymini_audio_sink", wav],
        capture_output=True, text=True,
    )
    if play.returncode != 0:
        log.warning("aplay rc=%s stderr=%r", play.returncode, play.stderr[:200])
    else:
        log.info("phase c -- TTS done")

    log.info("phase c -- goto_sleep() + disable_motors()")
    reachy.goto_sleep()
    reachy.disable_motors()


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--phase", choices=["a", "b", "c"], default="a")
    args = p.parse_args()

    log.info("smoke test phase=%s", args.phase)
    from reachy_mini import ReachyMini

    try:
        with ReachyMini() as reachy:
            log.info("connected to ReachyMini")
            handler = {"a": phase_a, "b": phase_b, "c": phase_c}[args.phase]
            handler(reachy)
    except Exception as e:
        log.exception("smoke test failed: %s", e)
        return 2

    log.info("smoke phase %s OK", args.phase)
    return 0


if __name__ == "__main__":
    sys.exit(main())
