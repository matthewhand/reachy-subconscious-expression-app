"""Pause in-process camera work while a chat runs (#208).

``REACHY_CHAT_CAMERA_PAUSE=1`` stops the guardian pulling and pose-processing
camera frames while a conversation is active: chat face-tracking holds its last
pose and the live camera-stream refresh pauses. Both resume when the chat ends.
The on-demand camera tool the chat can call is unaffected (one frame per call).
Off by default; any value other than "", "0" or "1" raises.
"""
from __future__ import annotations

import os

ENV = "REACHY_CHAT_CAMERA_PAUSE"


def enabled() -> bool:
    raw = (os.environ.get(ENV) or "").strip()
    if raw in ("", "0"):
        return False
    if raw == "1":
        return True
    raise ValueError(f"{ENV} must be 0 or 1, got {raw!r}")
