"""Helpers used by the conscious-side external tool files.

Lives in the installed package so external tool files (which are loaded by
the conv app via `spec_from_file_location` without adding the tools dir to
sys.path) can import these as a normal package import.
"""

from __future__ import annotations

import logging

log = logging.getLogger("desire_tools")


def get_queue():
    """Returns a process-local DesiresQueue. Lazy import to keep cold paths cheap."""
    from .queue import DesiresQueue
    return DesiresQueue()


def get_registry():
    """Returns the singleton PrimitiveRegistry."""
    from ..expression.primitives import default_registry
    return default_registry()


def build_desire(*, source, intent, prosody="calm", intensity=0.5,
                 duration_hint_s=2.0, interruptible=True,
                 primitives=None, tool_call_id=None, last_user_utterance=None):
    """Construct a MotionDesire with the conv app's tool-call metadata."""
    from .schema import MotionDesire, MotionDesireContext

    ctx = None
    if tool_call_id or last_user_utterance:
        ctx = MotionDesireContext(
            tool_call_id=tool_call_id,
            last_user_utterance=last_user_utterance,
        )
    return MotionDesire(
        source=source,
        intent=intent,
        prosody=prosody,
        intensity=intensity,
        duration_hint_s=duration_hint_s,
        interruptible=interruptible,
        primitives=primitives or [],
        context=ctx,
    )
