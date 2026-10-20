"""Wave-to-chat — wave at the robot to start a conversation (issue #48).

When ON (default) and the robot is awake-but-idle (Active, state IDLE, not
chatting / guarding / sleeping), the guardian samples the camera at a low
cadence and runs a light pose pass (``yolov8n-pose``). A person waving (wrist
above shoulder, swinging side to side — see ``behaviours/wave_detector``) makes
Reachy wave back with a greeting and enter chat, exactly like a wake-word
summon from IDLE.

* Only runs while IDLE in Active/Statue — never in Sleep (audio-only wake:
  the wave loop parks on a mode-change event and does not grab frames,
  run frame-diff, or pose), Guard (patrol owns camera + motors) or
  mid-conversation. Statue is a two-stage pipeline (issue #84): cheap
  motion first, pose only on motion or a 10 s forced check.
* ``cooldown_s`` (default 30 s) blocks re-triggering after a trigger AND after
  the robot was last busy, so a goodbye wave as a chat ends does not
  immediately restart it.
* Inert without the pose weights on disk (``yolov8n-pose.pt``); it logs once
  and never downloads at runtime (see ``guard/pose.py``).

This module owns the persistent config only. Detection logic lives in
``behaviours/wave_detector.py``; sequencing in ``guardian/wave_controller.py``;
camera wiring in the guardian orchestrator.

Env override of the file path: ``REACHY_WAVE_TO_CHAT_FILE``.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import NamedTuple

from ..core.state_paths import persistent_path

log = logging.getLogger("wave_to_chat")

DEFAULT_ENABLED = True
DEFAULT_COOLDOWN_S = 30.0
DEFAULT_MIN_WAVES = 1          # direction reversals needed (see WaveParams)
MIN_WAVES_RANGE = (1, 6)

WAVE_TO_CHAT_FILE: Path = persistent_path("REACHY_WAVE_TO_CHAT_FILE", "wave-to-chat")


class WaveConfig(NamedTuple):
    enabled: bool
    cooldown_s: float
    min_waves: int


DEFAULTS = WaveConfig(DEFAULT_ENABLED, DEFAULT_COOLDOWN_S, DEFAULT_MIN_WAVES)


def config() -> WaveConfig:
    """Current config; a missing/corrupt file reads back as the defaults."""
    try:
        d = json.loads(WAVE_TO_CHAT_FILE.read_text())
        enabled = bool(d.get("enabled", DEFAULT_ENABLED))
        cooldown = float(d.get("cooldown_s", DEFAULT_COOLDOWN_S))
        waves = int(d.get("min_waves", DEFAULT_MIN_WAVES))
    except (FileNotFoundError, OSError, ValueError, TypeError, AttributeError):
        return DEFAULTS
    if cooldown < 0:
        cooldown = DEFAULT_COOLDOWN_S
    if not MIN_WAVES_RANGE[0] <= waves <= MIN_WAVES_RANGE[1]:
        waves = DEFAULT_MIN_WAVES
    return WaveConfig(enabled, cooldown, waves)


def enabled() -> bool:
    return config().enabled


def set_config(*, enabled: bool | None = None, cooldown_s: float | None = None,
               min_waves: int | None = None) -> bool:
    """Persist (atomic). Omitted keys keep their value. Bad values -> False."""
    cur = config()
    try:
        en = bool(enabled) if enabled is not None else cur.enabled
        cd = float(cooldown_s) if cooldown_s is not None else cur.cooldown_s
        mw = int(min_waves) if min_waves is not None else cur.min_waves
    except (TypeError, ValueError):
        return False
    if cd < 0 or not MIN_WAVES_RANGE[0] <= mw <= MIN_WAVES_RANGE[1]:
        return False
    p = WAVE_TO_CHAT_FILE
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + f".tmp.{os.getpid()}")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps({"enabled": en, "cooldown_s": cd, "min_waves": mw}))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
    except OSError:
        log.warning("wave_to_chat set_config write to %s failed", p, exc_info=True)
        return False
    log.info("wave-to-chat config set: enabled=%s cooldown_s=%s min_waves=%s",
             en, cd, mw)
    return True
