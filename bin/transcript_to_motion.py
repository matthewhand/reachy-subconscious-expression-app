#!/usr/bin/env python3
"""Stage 3: transcript -> expression LLM -> motion desire.

Tails the motor-free conv app log (bin/conv_motorless.py) for finished USER
utterances, runs each through the M9 expression LLM (instructor + HF router,
gemma, structured MotionDesire output), and enqueues the result on the
DesiresQueue so the subconscious-body service plays the emotion/dance.

This is the read-only, decoupled bridge: it never touches motors. The
subconscious-body remains the single motor owner (M1.7).

Run (after conv_motorless.py is up and the body service is active):

  /venvs/apps_venv/bin/python \
    /home/pollen/reachy-subconscious-expression-app/bin/transcript_to_motion.py

Options:
  --log PATH     conv app log to tail (default /tmp/conv_motorless.log)
  --from-start   process existing lines too (default: only new lines)
  --once         process whatever is in the log then exit (for testing)
"""

from __future__ import annotations

import argparse
import logging
import re
import time

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s t2m | %(message)s",
)
log = logging.getLogger("t2m")

# Matches the conv app's console line:
#   ... console:674 | role=user content=Can you hear me, Richie?
USER_LINE = re.compile(r"role=user content=(?P<text>.+?)\s*$")


def categorise(text: str):
    """Run one utterance through the expression LLM. Returns MotionDesire|None."""
    from reachy_subconscious_expression_app.subconscious.expression_llm import (
        instructor_llm,
        load_express_prompt,
    )

    history = [{"role": "user", "content": text}]
    prompt = load_express_prompt()
    return instructor_llm(history, prompt)


def enqueue(desire) -> None:
    from reachy_subconscious_expression_app.core.queue import DesiresQueue

    # Mark as a reaction so the executor wakes motors + treats it as explicit.
    try:
        desire = desire.model_copy(update={"source": "reaction"})
    except Exception:
        pass
    DesiresQueue().enqueue(desire)


def _publish_transcript_event(text: str, desire, latency_s: float) -> None:
    """Best-effort: append the heard utterance + its categorisation to the
    M59 transcript ring so the WebUI shows everything heard. ``desire`` may be
    None (LLM produced no categorisation) — we still record the heard text.
    Never raises into the bridge's tail loop.
    """
    try:
        from reachy_subconscious_expression_app.core import live_contracts
        from reachy_subconscious_expression_app.llm.llm_models import read_current_model

        live_contracts.append_transcript_event(
            text=text,
            role="user",
            intent=getattr(desire, "intent", None) if desire is not None else None,
            primitives=getattr(desire, "primitives", None) if desire is not None else None,
            intensity=getattr(desire, "intensity", None) if desire is not None else None,
            announce_text=(
                getattr(desire, "announce_text", None) if desire is not None else None
            ),
            latency_s=latency_s,
            model=read_current_model(),
        )
    except Exception:
        log.debug("transcript event append failed", exc_info=True)


def handle(text: str) -> None:
    text = text.strip()
    if not text:
        return
    log.info("heard: %r", text)
    t0 = time.monotonic()
    desire = categorise(text)
    dt = time.monotonic() - t0
    # Record the heard utterance + categorisation (even when None) for the UI.
    _publish_transcript_event(text, desire, dt)
    if desire is None:
        log.warning("no desire (LLM returned None) after %.2fs — skipping", dt)
        return
    log.info(
        "categorised in %.2fs -> intent=%s primitives=%s intensity=%s announce=%r",
        dt,
        getattr(desire, "intent", "?"),
        getattr(desire, "primitives", []),
        getattr(desire, "intensity", "?"),
        getattr(desire, "announce_text", None),
    )
    enqueue(desire)
    log.info("enqueued desire -> subconscious-body will play it")


def tail(path: str, from_start: bool, once: bool) -> int:
    import os

    while not os.path.exists(path):
        log.info("waiting for log file %s ...", path)
        time.sleep(1)

    with open(path, "r", encoding="utf-8", errors="replace") as f:
        if not from_start:
            f.seek(0, os.SEEK_END)
        log.info("tailing %s (from_start=%s)", path, from_start)
        while True:
            line = f.readline()
            if line:
                m = USER_LINE.search(line)
                if m:
                    handle(m.group("text"))
                continue
            if once:
                return 0
            time.sleep(0.4)


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--log", default="/tmp/conv_motorless.log")
    p.add_argument("--from-start", action="store_true")
    p.add_argument("--once", action="store_true")
    args = p.parse_args()
    return tail(args.log, args.from_start, args.once)


if __name__ == "__main__":
    raise SystemExit(main())
