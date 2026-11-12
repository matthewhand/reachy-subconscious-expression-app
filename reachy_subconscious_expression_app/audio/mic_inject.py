"""Test-only mic injection: WAV clips dropped in a spool dir replace the mic.

OFF unless ``REACHY_TEST_MIC_INJECT_DIR`` names a directory. When set, the
directory must exist, be owned by this user and not be group/world
writable; otherwise injection is refused with an ERROR (never a silent
fallback). While active, every 16 kHz mic block read by the wake-word
listener (consumer ``"wake"``) and by the conversation input that feeds
VAD and the Pipecat track (consumer ``"conv"``) passes through :func:`mix`.

Drop a mono 16-bit 16 kHz ``*.wav`` into the dir (write to ``x.wav.part``
then rename). It is loaded, deleted from the spool, and placed on a wall
clock timeline after any clip still playing. Each consumer hears it in
real time, replacing the real mic samples for the clip's duration. A
consumer that starts after a clip ended does not hear it. Bad files are
renamed ``*.rejected`` and logged. Nothing is recorded or written.
"""

from __future__ import annotations

import logging
import os
import stat
import threading
import time
import wave
from collections.abc import Callable
from dataclasses import dataclass

import numpy as np

log = logging.getLogger(__name__)

ENV_DIR = "REACHY_TEST_MIC_INJECT_DIR"
RATE = 16000
POLL_S = 0.2
_RESYNC_SAMPLES = RATE // 2  # cursor drifted >0.5 s from wall time: resync


@dataclass
class _Clip:
    name: str
    pcm: np.ndarray  # int16 mono
    start: int  # timeline sample index

    @property
    def end(self) -> int:
        return self.start + len(self.pcm)


def _unsafe_reason(path: str) -> str | None:
    try:
        st = os.stat(path)
    except OSError as e:
        return f"cannot stat ({e.__class__.__name__})"
    if not stat.S_ISDIR(st.st_mode):
        return "not a directory"
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        return "not owned by this user"
    if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        return "group/world writable"
    return None


class MicInjector:
    def __init__(
        self,
        spool_dir: str,
        *,
        clock: Callable[[], float] = time.monotonic,
        poll_s: float = POLL_S,
    ) -> None:
        self.spool_dir = spool_dir
        self._clock = clock
        self._poll_s = poll_s
        self._ref = clock()
        self._last_poll = float("-inf")
        self._clips: list[_Clip] = []
        self._cursor: dict[str, int | None] = {}
        self._lock = threading.Lock()
        self._last_err = float("-inf")

    def _now_pos(self) -> int:
        return round((self._clock() - self._ref) * RATE)

    def _load(self, path: str, name: str) -> np.ndarray | None:
        try:
            with wave.open(path, "rb") as w:
                fmt = (w.getnchannels(), w.getsampwidth(), w.getframerate())
                if fmt != (1, 2, RATE):
                    raise ValueError(f"need mono/16-bit/{RATE} Hz, got {fmt}")
                pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).copy()
        except (OSError, EOFError, wave.Error, ValueError) as e:
            log.error("TEST MIC INJECTION: %s rejected: %s", name, e)
            try:
                os.replace(path, path + ".rejected")
            except OSError:
                log.error("TEST MIC INJECTION: could not rename %s", name)
            return None
        try:
            os.remove(path)
        except OSError as e:
            # Leaving it would replay the clip on every poll: refuse it instead.
            log.error(
                "TEST MIC INJECTION: %s not played, could not remove: %s", name, e
            )
            return None
        return pcm

    def _poll(self, now_pos: int) -> None:
        try:
            names = sorted(n for n in os.listdir(self.spool_dir) if n.endswith(".wav"))
        except OSError:
            log.error("TEST MIC INJECTION: spool unreadable: %s", self.spool_dir)
            return
        for name in names:
            pcm = self._load(os.path.join(self.spool_dir, name), name)
            if pcm is None or len(pcm) == 0:
                continue
            start = max([now_pos] + [c.end for c in self._clips])
            self._clips.append(_Clip(name, pcm, start))
            log.warning(
                "TEST MIC INJECTION: playing %s (%.2fs) into wake word + "
                "conversation mic",
                name,
                len(pcm) / RATE,
            )

    def mix(self, consumer: str, block: np.ndarray) -> np.ndarray:
        """Never raises: on an internal error the real mic block is returned
        and an ERROR is logged (at most every 10 s), so a test aid can never
        deafen the wake word or the conversation."""
        try:
            return self._mix(consumer, block)
        except Exception:  # must not break the mic loops
            now = time.monotonic()
            if now - self._last_err >= 10.0:
                self._last_err = now
                log.exception("TEST MIC INJECTION: mix failed; using the real mic")
            return block

    def _mix(self, consumer: str, block: np.ndarray) -> np.ndarray:
        n = len(block)
        with self._lock:
            now_pos = self._now_pos()
            if self._clock() - self._last_poll >= self._poll_s:
                self._last_poll = self._clock()
                self._poll(now_pos)
            self._clips = [c for c in self._clips if c.end > now_pos - 2 * RATE]
            if not self._clips:
                self._cursor[consumer] = None
                return block
            pos = self._cursor.get(consumer)
            if pos is None or abs(pos + n - now_pos) > _RESYNC_SAMPLES:
                pos = now_pos - n
            self._cursor[consumer] = pos + n
            out = None
            for c in self._clips:
                lo, hi = max(pos, c.start), min(pos + n, c.end)
                if lo >= hi:
                    continue
                if out is None:
                    out = np.array(block, dtype=np.int16, copy=True)
                out[lo - pos : hi - pos] = c.pcm[lo - c.start : hi - c.start]
            return block if out is None else out


_DISABLED = object()
_singleton: object | MicInjector | None = None
_init_lock = threading.Lock()


def _get() -> object | MicInjector:
    global _singleton
    if _singleton is None:
        with _init_lock:
            if _singleton is None:
                path = os.environ.get(ENV_DIR, "").strip()
                if not path:
                    _singleton = _DISABLED
                else:
                    why = _unsafe_reason(path)
                    if why:
                        log.error(
                            "TEST MIC INJECTION DISABLED: %s=%s is %s",
                            ENV_DIR,
                            path,
                            why,
                        )
                        _singleton = _DISABLED
                    else:
                        log.warning(
                            "TEST MIC INJECTION ACTIVE: WAV files dropped in %s "
                            "REPLACE the real mic for wake word + conversation. "
                            "Test only; unset %s to disable.",
                            path,
                            ENV_DIR,
                        )
                        _singleton = MicInjector(path)
    return _singleton


def active() -> bool:
    return isinstance(_get(), MicInjector)


def mix(consumer: str, block: np.ndarray) -> np.ndarray:
    """Return ``block`` (int16 mono 16 kHz) with any injected clip applied."""
    inj = _singleton if _singleton is not None else _get()
    if inj is _DISABLED:
        return block
    return inj.mix(consumer, block)  # type: ignore[union-attr]


def reset_for_tests() -> None:
    global _singleton
    _singleton = None
