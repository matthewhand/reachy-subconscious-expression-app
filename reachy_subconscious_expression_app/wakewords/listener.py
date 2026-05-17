"""Mic → feature-extract → wake-word detector pipeline.

Thread design: one background thread reads from the mic (via sounddevice),
feeds raw 16-bit PCM @ 16 kHz into pymicro_features.MicroFrontend to get
spectral features, then fans the features out to EVERY loaded WakeModel's
``process_streaming()``. On detection, invokes the user-supplied callback
off the thread with the name of the model that actually fired.

Multi-model loading (added for the okay_nabu + okay_computer fallback):
``model_name`` accepts EITHER a single string (back-compat) OR a list. ALL
named models are loaded once at startup and share the single audio loop;
per-model load failures are logged WARN and skipped without aborting the
listener. If every model fails to load, the loop logs an error and exits.

A global cooldown (``COOLDOWN_S``) is preserved across the full detector
pool — the first model to trigger an utterance wins; same-utterance hits
from sibling detectors are suppressed.

Lifecycle:
  WakeWordListener("okay_nabu", on_detected).start()         # single
  WakeWordListener(["okay_nabu", "okay_computer"], cb).start()  # pair
  ...
  listener.stop()                                            # graceful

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
COOLDOWN_S = 1.5  # don't double-fire on the same utterance (global across all detectors)


class WakeWordListener:
    """Always-on wake-word detection. Fires a callback on detection.

    Accepts either a single model name (back-compat) or a list; in the list
    case ALL detectors are loaded + fed the same audio frames. First model
    to trigger wins (global COOLDOWN_S suppresses sibling triggers on the
    same utterance).
    """

    def __init__(
        self,
        model_name: str | list[str],
        on_detected: Callable[[str, float], None],
        models_dir: Optional[Path] = None,
        *,
        sample_rate: int = SAMPLE_RATE_HZ,
        block_size: int = BLOCK_SIZE,
    ) -> None:
        if isinstance(model_name, str):
            self.model_names: list[str] = [model_name]
        else:
            self.model_names = list(model_name)
        if not self.model_names:
            raise ValueError("WakeWordListener: model_name list cannot be empty")
        # Back-compat: callers (tests, log lines) still read .model_name.
        self.model_name = self.model_names[0]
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
        thread_label = ",".join(self.model_names)
        self._thread = threading.Thread(
            target=self._run, name=f"wake-listener({thread_label})", daemon=True,
        )
        self._thread.start()
        log.info("listener started (models=%s)", self.model_names)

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
            import numpy as np
            import sounddevice as sd
            from pymicro_features import MicroFrontend
        except ImportError as e:
            log.error("required lib missing: %s — listener cannot run", e)
            return

        # Load ALL configured detectors. Per-model failures are warn+skip; if
        # nothing loaded we bail out (otherwise the loop would just burn CPU).
        detectors: list[tuple[str, object]] = []
        for name in self.model_names:
            try:
                det = wakeword_registry.load(name, self.models_dir)
            except Exception as e:
                log.warning(
                    "could not load wake model %r: %s — skipping", name, e,
                )
                continue
            detectors.append((name, det))
        if not detectors:
            log.error(
                "no wake models loaded successfully (tried %s) — listener exiting",
                self.model_names,
            )
            return
        log.info(
            "wake detectors active: %s", [name for name, _ in detectors],
        )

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
                    # pymicro_features 2.x returns a `MicroFrontendOutput`
                    # wrapper with `.features` (a sequence of spectral values)
                    # + `.samples_read`. pymicro_wakeword's process_streaming()
                    # wants a numpy array reshaped to (1, 1, N) — see the
                    # library's own helper at MicroWakeWordFeatures.process_streaming.
                    # 1.x backward-compat: if `features` is already array-like,
                    # use it directly + reshape.
                    if features is None:
                        continue
                    feat_arr = getattr(features, "features", features)
                    if not feat_arr:
                        # 2.x: empty MicroFrontendOutput.features means "not
                        # enough audio yet"; skip until we have a full window.
                        continue
                    detector_input = np.array(feat_arr).reshape(
                        (1, 1, len(feat_arr))
                    )
                    # Fan the SAME features out to every loaded detector. First
                    # one that fires wins; the global cooldown blocks sibling
                    # hits on the same utterance.
                    for name, detector in detectors:
                        try:
                            detected = detector.process_streaming(detector_input)
                        except Exception:
                            log.exception(
                                "detector %r raised on chunk; continuing", name,
                            )
                            continue
                        if not detected:
                            continue
                        now = time.monotonic()
                        if now - self._last_detection_ts < COOLDOWN_S:
                            # Another detector (or this one) just fired; suppress.
                            break
                        self._last_detection_ts = now
                        log.info("WAKE: %s", name)
                        try:
                            self.on_detected(name, 1.0)
                        except Exception:
                            log.exception("on_detected callback raised")
                        # Stop scanning further detectors for this frame —
                        # we've already fired and the global cooldown will
                        # gate the next utterance anyway.
                        break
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
