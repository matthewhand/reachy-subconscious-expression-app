"""Mic → feature-extract → wake-word detector pipeline.

Thread design: one background thread reads from the mic (via sounddevice),
feeds raw 16-bit PCM @ 16 kHz into pymicro_features.MicroFrontend to get
spectral features, then into the loaded WakeModel.process_streaming().
On detection, invokes the user-supplied callback off the thread.

Lifecycle:
  WakeWordListener("okay_nabu", on_detected).start()  # background thread
  ...
  listener.stop()                                     # graceful

The listener also tracks the stop-word in parallel so the conversation can
be ended by voice during M8+. For now it only invokes the wake callback;
the stop hook is wired in M8.
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from . import ambient_noise
from . import registry as wakeword_registry

log = logging.getLogger("wakeword-listener")


SAMPLE_RATE_HZ = 16_000
DTYPE = "int16"
# pymicro_features expects 10ms frames (160 samples @ 16 kHz). We grab
# 30ms chunks (480 samples) and let MicroFrontend internally batch.
BLOCK_SIZE = 480
COOLDOWN_S = 1.5  # don't double-fire on the same utterance


class WakeWordListener:
    """Always-on wake-word detection. Fires a callback on detection."""

    def __init__(
        self,
        model_name: str,
        on_detected: Callable[[str, float], None],
        models_dir: Optional[Path] = None,
        *,
        sample_rate: int = SAMPLE_RATE_HZ,
        block_size: int = BLOCK_SIZE,
    ) -> None:
        self.model_name = model_name
        self.on_detected = on_detected
        self.models_dir = models_dir or wakeword_registry.MODELS_DIR
        self.sample_rate = sample_rate
        self.block_size = block_size
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_detection_ts: float = 0.0

    # ---- lifecycle -------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            log.warning("listener already running")
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name=f"wake-listener({self.model_name})", daemon=True,
        )
        self._thread.start()
        log.info("listener started (model=%s)", self.model_name)

    def stop(self, timeout: float = 2.0) -> None:
        if self._thread is None:
            return
        self._stop.set()
        self._thread.join(timeout=timeout)
        if self._thread.is_alive():
            log.warning("listener did not stop cleanly within %.1fs", timeout)
        self._thread = None
        log.info("listener stopped")

    # ---- internal --------------------------------------------------------

    def _run(self) -> None:
        try:
            self._loop()
        except Exception:
            log.exception("listener thread crashed")

    def _loop(self) -> None:
        try:
            import sounddevice as sd
            from pymicro_features import MicroFrontend
        except ImportError as e:
            log.error("required lib missing: %s — listener cannot run", e)
            return

        try:
            detector = wakeword_registry.load(self.model_name, self.models_dir)
        except Exception as e:
            log.exception("could not load wake model %r: %s", self.model_name, e)
            return

        frontend = MicroFrontend()
        log.info("listening on default input @ %d Hz, blocksize=%d",
                 self.sample_rate, self.block_size)

        # M50.1 — start the ambient-noise rolling-RMS publisher alongside
        # the wake-word loop. Reuses our mic frames (no second stream).
        # Best-effort: never let the publisher take down detection.
        try:
            publisher = ambient_noise.get_publisher()
            publisher.start()
        except Exception:
            log.exception(
                "ambient-noise publisher failed to start — continuing without it",
            )
            publisher = None  # type: ignore[assignment]

        try:
            with sd.InputStream(
                samplerate=self.sample_rate,
                blocksize=self.block_size,
                dtype=DTYPE,
                channels=1,
            ) as stream:
                while not self._stop.is_set():
                    audio, _ = stream.read(self.block_size)
                    # M50.1 — compute + record RMS BEFORE feature extraction
                    # so even cheap-RMS failures cannot break wake detection.
                    if publisher is not None:
                        try:
                            rms = ambient_noise.compute_rms(audio.flatten())
                            publisher.update_rms(rms)
                        except Exception:
                            log.warning(
                                "ambient-noise RMS update failed; continuing",
                                exc_info=True,
                            )
                    # audio is (block_size, 1) int16; flatten to bytes for the frontend
                    pcm = audio.flatten().tobytes()
                    features = frontend.process_samples(pcm)
                    if features is None or len(features) == 0:
                        continue
                    try:
                        detected = detector.process_streaming(features)
                    except Exception:
                        log.exception("detector raised on chunk; continuing")
                        continue
                    if not detected:
                        continue
                    now = time.monotonic()
                    if now - self._last_detection_ts < COOLDOWN_S:
                        continue
                    self._last_detection_ts = now
                    log.info("WAKE: %s", self.model_name)
                    try:
                        self.on_detected(self.model_name, 1.0)
                    except Exception:
                        log.exception("on_detected callback raised")
        except Exception:
            log.exception("audio stream error")
        finally:
            # M50.1 — stop the publisher cleanly when the listener exits.
            # Belt-and-braces try/except so a publisher hiccup can never
            # leak past the loop teardown.
            if publisher is not None:
                try:
                    publisher.stop()
                except Exception:
                    log.exception("ambient-noise publisher stop raised")
