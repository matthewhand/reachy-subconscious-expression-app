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
import wave
from pathlib import Path

from ..core.state_paths import persistent_path

log = logging.getLogger("boot_chime")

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


def play() -> bool:
    """Play the chime now (blocking) through the active TTS audio sink.
    Best-effort: returns True on success, False on any failure — never raises
    (a boot cue must not be able to break startup)."""
    try:
        from ..tts import audio_sink
        wav = ensure_chime_wav()
        return bool(audio_sink.get_sink().play_blocking(wav))
    except Exception:  # noqa: BLE001
        log.exception("boot chime play failed (non-fatal)")
        return False
