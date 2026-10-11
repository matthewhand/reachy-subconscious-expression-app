"""Start-of-service speaker level (issue #56, C12).

Called from the guardian unit's ``ExecStartPre``. It replaces the
unconditional ``amixer sset PCM 100% unmute``, which ran on every
(re)start: a night-time crash loop blared at full volume and overrode night
volume on every restart.

Policy:

* sleep lock held → leave the mixer alone. The guardian boots straight into
  SLEEPING and fades / mutes the amp itself.
* night phase (audio.night_volume) → the configured night level.
* otherwise → 100% (the historical M22.6 behaviour, so boot announcements
  stay audible on a fresh Pi whose ALSA state dropped to ~62%).

``REACHY_TTS_VOLUME_OPTOUT=1`` skips it entirely (headphones). It always
exits 0, because a missing amixer or sound card must never block startup.
"""

from __future__ import annotations

import logging
import os
import sys
from datetime import datetime

log = logging.getLogger("audio.boot_volume")

_ON = ("1", "true", "yes", "on")


def target_percent(now: datetime | None = None) -> int | None:
    """Percent to apply at service start, or None to leave the mixer alone."""
    if (os.environ.get("REACHY_TTS_VOLUME_OPTOUT") or "").strip().lower() in _ON:
        return None
    try:
        from ..behaviours import sleep_lock
        if sleep_lock.is_locked():
            return None
    except Exception:
        log.debug("sleep-lock check failed; assuming unlocked", exc_info=True)
    try:
        from . import night_volume
        st = night_volume.status(now)
        if st.get("phase") == "night":
            return int(st.get("volume_pct", night_volume.DEFAULT_PCT))
    except Exception:
        log.debug("night-volume status failed; using day level", exc_info=True)
    try:                      # issue #65: the owner's preferred level
        from ..core import user_settings
        return int(user_settings.get("volume_pct", 100))
    except Exception:
        return 100


def main(argv: list[str] | None = None, controller=None) -> int:
    logging.basicConfig(level=logging.INFO, format="[boot-volume] %(message)s")
    try:
        pct = target_percent()
        if pct is None:
            log.info("leaving the mixer unchanged (opt-out or sleep lock)")
            return 0
        if controller is None:
            from .volume import VolumeController
            controller = VolumeController()
        ok = controller.set_percent(pct)
        log.info("PCM set to %d%% (%s)", pct, "ok" if ok else "amixer failed")
    except Exception:
        log.warning("boot volume failed (non-fatal)", exc_info=True)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main(sys.argv[1:]))
