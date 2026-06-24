"""Boot chime — a short sound on startup so an operator knows the robot is up,
even in a silent boot (``disabled`` / ``sleep`` mode, where nothing is spoken).

Persistent toggle, default ON. The chime is a self-contained two-note tone
generated with the stdlib :mod:`wave` module — no TTS / piper / network
dependency, so it can't be taken down by an LLM or voice-engine outage — and is
played DIRECTLY through the TTS audio sink (``aplay`` / the daemon media sink),
bypassing the motion/desire queue. That matters: in ``disabled``/``sleep`` boot
the subconscious goes to sleep and never drains the queue, so a queue-based
announce would be silent; this plays regardless.

The guardian calls :func:`play` once at startup (in a daemon thread) when
:func:`enabled`. The WebUI exposes the toggle as ``GET``/``POST /boot_chime``.

Audibility note: the chime plays at the current ALSA level. On a fresh boot the
unit's ``ExecStartPre`` resets PCM to full, so it's audible; after a mid-session
restart while the volume is faded (e.g. the robot was asleep) it may be quiet.
"""

from __future__ import annotations

import logging
import math
import os
import struct
import subprocess
import time
import wave
from pathlib import Path

from ..core.state_paths import persistent_path

log = logging.getLogger("boot_chime")

# Let the daemon audio pipeline warm up before playing — at boot the
# MediaAudioSink is registered only moments before this runs and can drop the
# first clip while it's still coming up.
_SETTLE_S = float(os.environ.get("REACHY_BOOT_CHIME_SETTLE_S", "1.5"))
# If the ALSA volume is faded/low (e.g. the robot was asleep before a restart),
# floor it to this so the chime is actually heard. A fresh boot is already at
# full (the unit's ExecStartPre), so this is a no-op there.
_AUDIBLE_FLOOR_PCT = int(os.environ.get("REACHY_BOOT_CHIME_MIN_VOLUME_PCT", "60"))

# Persistent. File contents: "on" | "off". MISSING == on (default — the operator
# gets an audible "I'm up" cue out of the box; they opt out from the dashboard).
BOOT_CHIME_FILE: Path = persistent_path("REACHY_BOOT_CHIME_FILE", "boot-chime")

# Cached generated tone (regenerated if absent). On /tmp by design — cheap to
# rebuild, and never something the operator edits.
_CHIME_WAV = Path(os.environ.get("REACHY_BOOT_CHIME_WAV", "/tmp/reachy-boot-chime.wav"))
_RATE = 22050
# Two ascending notes — a friendly "online" rise (D5 → A5).
_NOTES = ((587.33, 0.18), (880.0, 0.30))


def enabled() -> bool:
    """Whether to play a chime on boot. Default ON: a missing/unreadable file
    means on; only an explicit ``off`` (or off-synonym) silences it."""
    try:
        raw = BOOT_CHIME_FILE.read_text().strip().lower()
    except FileNotFoundError:
        return True
    except Exception:  # noqa: BLE001
        log.debug("boot_chime enabled() read failed; defaulting on", exc_info=True)
        return True
    return raw not in ("off", "0", "false", "no")


def set_enabled(value: bool) -> None:
    """Persist the boot-chime toggle. Atomic write (tmp + os.replace)."""
    v = "on" if value else "off"
    BOOT_CHIME_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = BOOT_CHIME_FILE.with_suffix(BOOT_CHIME_FILE.suffix + f".tmp.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as _f:
        _f.write(v)
        _f.flush()
        os.fsync(_f.fileno())
    os.replace(tmp, BOOT_CHIME_FILE)
    log.info("boot chime set to %s", v)


def ensure_chime_wav(path: Path | None = None) -> Path:
    """Generate the chime WAV once (cached). Stdlib only; mono 16-bit. Each note
    fades out at its tail so there's no click between/after notes."""
    p = path or _CHIME_WAV
    if p.exists():
        return p
    frames = bytearray()
    for freq, dur in _NOTES:
        n = int(_RATE * dur)
        fade = max(1, int(0.04 * _RATE))  # ~40 ms tail fade
        for i in range(n):
            env = min(1.0, (n - i) / fade)
            val = int(0.35 * 32767 * env * math.sin(2 * math.pi * freq * i / _RATE))
            frames += struct.pack("<h", val)
    p.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(p), "w") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(_RATE)
        w.writeframes(bytes(frames))
    return p


def _ensure_audible() -> None:
    """Best-effort: if the ALSA volume is faded/low, raise it to an audible
    floor so the chime is heard. Leaves a healthy volume untouched. Never
    raises."""
    try:
        from ..audio.volume import VolumeController
        vc = VolumeController()
        cur = vc.current_percent()
        if cur is None or cur < _AUDIBLE_FLOOR_PCT:
            vc.set_percent(_AUDIBLE_FLOOR_PCT)
            log.info("boot chime: raised volume %s%% -> %d%% for audibility",
                     cur, _AUDIBLE_FLOOR_PCT)
    except Exception:  # noqa: BLE001
        log.debug("boot chime volume floor failed (non-fatal)", exc_info=True)


def play() -> bool:
    """Play the chime now (blocking). Robust + verbose so a boot can CONFIRM it
    sounded: floor the volume, let the audio pipeline settle, play through the
    active sink, and fall back to a direct ``aplay`` if that sink isn't ready
    yet (the MediaAudioSink can be mid-warmup at boot). Returns True if any path
    played it; best-effort, never raises (a boot cue must not break startup)."""
    try:
        wav = ensure_chime_wav()
    except Exception:  # noqa: BLE001
        log.exception("boot chime: WAV generation failed")
        return False
    _ensure_audible()
    if _SETTLE_S > 0:
        time.sleep(_SETTLE_S)  # let the daemon audio pipeline come up
    # 1) the active sink (MediaAudioSink in the folded app)
    try:
        from ..tts import audio_sink
        if audio_sink.get_sink().play_blocking(wav):
            log.info("boot chime played (active sink)")
            return True
        log.warning("boot chime: active sink returned failure — trying aplay")
    except Exception:  # noqa: BLE001
        log.warning("boot chime: active sink raised — trying aplay", exc_info=True)
    # 2) direct aplay fallback (verified to coexist with the daemon audio)
    try:
        from ..tts.engines import AUDIO_DEVICE
        rc = subprocess.run(["aplay", "-q", "-D", AUDIO_DEVICE, str(wav)],
                            capture_output=True, timeout=10)
        if rc.returncode == 0:
            log.info("boot chime played (aplay fallback)")
            return True
        log.warning("boot chime: aplay rc=%d stderr=%r", rc.returncode,
                    (rc.stderr or b"")[:200])
    except Exception:  # noqa: BLE001
        log.exception("boot chime: aplay fallback failed")
    return False
