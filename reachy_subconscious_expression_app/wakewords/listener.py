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

The two libraries (configurable global pref + per-model type) are pymicro
(TFLite) and pyopen (ONNX); see wakewords/registry and armed_set.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from ..audio import ambient_noise
from ..audio import mic_inject
from . import gating as wake_gating
from . import registry as wakeword_registry
from .sensitivity import WakeSensitivitySchedule

log = logging.getLogger("wakeword-listener")


SAMPLE_RATE_HZ = 16_000
DTYPE = "int16"
# pymicro_features expects 10ms frames (160 samples @ 16 kHz). We grab
# 30ms chunks (480 samples) and let MicroFrontend internally batch.
BLOCK_SIZE = 480
COOLDOWN_S = 1.5  # don't double-fire on the same utterance (global across all detectors)

# M89 — fallback "base" the sensitivity curve raises FROM for detectors that
# expose no numeric probability_cutoff of their own (the OpenWakeWord path,
# which yields raw float scores). MicroWakeWord — every bundled model — carries
# its own cutoff and never uses this. A score must clear effective_threshold(
# _DEFAULT_SCORE_BASE, now) to fire while the curve is engaged; this only ever
# applies when engaged, so the default OWW path is left untouched.
_DEFAULT_SCORE_BASE = 0.5


def _is_score_iterable(obj: object) -> bool:
    """True if ``obj`` is an iterable of detector scores (e.g. the OpenWakeWord
    ``process_streaming`` generator) rather than a plain bool/None.

    MicroWakeWord returns ``bool``/``None``; OpenWakeWord returns a generator
    yielding floats. We must not treat a bool as iterable, so booleans (and
    None) are explicitly excluded.
    """
    if obj is None or isinstance(obj, (bool, int, float)):
        return False
    return hasattr(obj, "__iter__")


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
        sensitivity: Optional[WakeSensitivitySchedule] = None,
        on_stop: Optional[Callable[[str, float], None]] = None,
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
        # #302 — non-LLM sleep/stop path. When the always-on stop-word ("stop")
        # fires, route it to ``on_stop`` (if provided) instead of the wake
        # callback, so a local-pipeline turn can be ended by voice without the
        # LLM calling a tool and without keyword-matching the transcript.
        self.on_stop = on_stop
        # Optional in-process taps, both called from the audio thread with the
        # block just read (never stored, never written to disk):
        #   noise_tap(rms: float)   - per-block RMS (noise-to-Statue, #63)
        #   frame_tap(pcm: bytes)   - raw int16 PCM of the block; only set for
        #                             the short voice-release window (#62)
        # Both must be cheap and must never raise (exceptions are swallowed).
        self.noise_tap: Optional[Callable[[float], None]] = None
        self.frame_tap: Optional[Callable[[bytes], None]] = None
        # #201: reads where the driver reported dropped input (the dsnoop
        # capture buffer is only ~48-64 ms, so a stalled reader loses audio).
        self.overflow_count = 0
        self._overflow_unreported = 0
        self._overflow_reported_at = float("-inf")
        self.models_dir = models_dir or wakeword_registry.MODELS_DIR
        self.sample_rate = sample_rate
        self.block_size = block_size
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_detection_ts: float = 0.0
        self._last_stop_detection_ts = float("-inf")
        self._stop_only = threading.Event()
        # M59.7 — "armed" gate. The audio loop ALWAYS keeps reading the stream
        # (so the OS capture buffer never overflows + ambient-noise RMS keeps
        # updating), but when this is cleared it stops routing frames to the
        # wake detectors — effectively disarming the wake-word. Used to disarm
        # during an active conversation: the conversation backend's own VAD is
        # listening to the user from there, and the robot's own TTS would
        # otherwise false-trigger the detector. Armed by default — the
        # listener's primary job is the mic-driven path out of SLEEPING.
        self._armed = threading.Event()
        self._armed.set()
        # Exclusive RAM: detectors are resident only while Sleep holds the
        # wakeword budget. Active/Guard unload them so YOLO can load. The
        # audio loop + ambient RMS stay up either way.
        self._models_wanted = threading.Event()
        self._models_wanted.set()
        self._models_resident = threading.Event()
        # M89 — sleep→wake sensitivity curve. ONE shared instance per listener,
        # engaged via on_sleep() the moment a sleep is committed (alongside the
        # M82 detector reset on re-arm) and cleared via on_wake() the instant a
        # real wake is accepted. NOT engaged is the identity state: is_locked
        # False, effective_threshold == base — so until on_sleep() is ever
        # called the detection path below is byte-for-byte unchanged.
        # M67 — ``sensitivity`` lets the guardian's live re-arm hand the
        # REPLACEMENT listener the outgoing listener's schedule, so a model
        # swap during the post-sleep lockout/ramp cannot reset the curve.
        # None (every other caller) keeps the historical fresh instance.
        self._sensitivity = sensitivity or WakeSensitivitySchedule()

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

    # ---- arm / disarm (M59.7) -------------------------------------------

    def pause(self) -> None:
        """Disarm the wake word, preserving an explicitly enabled Stop-only lane.

        The audio stream keeps draining (no overflow) and ambient-noise RMS
        keeps publishing. Without the Stop-only lane, the listener skips feature
        extraction and detection. Used while a conversation is active. Idempotent;
        safe to call from any thread (it only sets an Event, never joins), so a
        wake-event callback can disarm itself mid-flight.
        """
        if self._armed.is_set():
            log.info("wake-word disarmed (frames no longer routed to detectors)")
        self._armed.clear()

    def set_stop_only(self, enabled: bool) -> None:
        """Allow only the local Stop detector while a separate-worker call is active."""
        if enabled and self.on_stop is not None:
            self._stop_only.set()
        else:
            self._stop_only.clear()

    def resume(self) -> None:
        """Re-arm the wake-word: resume routing mic frames to the detectors.

        Idempotent. On the disarm→arm edge the loop rebuilds its feature
        generator so audio buffered before the pause can't produce a spurious
        detection on resume.
        """
        if not self._armed.is_set():
            log.info("wake-word armed (frames routed to detectors again)")
        self._armed.set()

    def is_armed(self) -> bool:
        """True iff mic frames are currently routed to the wake detectors."""
        return self._armed.is_set()

    # ---- exclusive RAM (wakeword XOR vision) -----------------------------

    def models_wanted(self) -> bool:
        """True iff Sleep policy wants TFLite/ONNX detectors resident."""
        return self._models_wanted.is_set()

    def models_resident(self) -> bool:
        """True iff the audio loop currently holds loaded detectors."""
        return self._models_resident.is_set()

    def unload_models(self) -> None:
        """Drop wake detectors so vision can take the RAM.

        The mic stream and ambient-RMS publisher keep running. Also
        disarms so a half-unloaded pool cannot fire. Idempotent.
        """
        if self._models_wanted.is_set():
            log.info("wake-word models: unload requested (vision budget)")
        self._models_wanted.clear()
        self.pause()

    def load_models(self) -> None:
        """Ask the audio loop to load detectors again (Sleep budget).

        Does not re-arm — :meth:`resume` is a separate policy decision.
        Idempotent.
        """
        if not self._models_wanted.is_set():
            log.info("wake-word models: load requested (sleep budget)")
        self._models_wanted.set()

    def _load_detector_pool(
        self, names: tuple[str, ...] | None = None,
    ) -> list[tuple[str, object, float | None]]:
        """Load the requested models. Per-model failures are skipped."""
        detectors: list[tuple[str, object, float | None]] = []
        for name in self.model_names if names is None else names:
            try:
                det = wakeword_registry.load(name, self.models_dir)
            except Exception as e:
                log.warning(
                    "could not load wake model %r: %s — skipping", name, e,
                )
                continue
            base_cutoff = getattr(det, "probability_cutoff", None)
            try:
                base_cutoff = float(base_cutoff) if base_cutoff is not None else None
            except (TypeError, ValueError):
                base_cutoff = None
            detectors.append((name, det, base_cutoff))
        return detectors

    def _classify_open_names(
        self, detectors: list[tuple[str, object, float | None]],
    ) -> set[str]:
        open_names: set[str] = set()
        try:
            avail = wakeword_registry.list_models(self.models_dir)
            for name, _, _ in detectors:
                m = avail.get(name)
                if m and m.library == "openWakeWord":
                    open_names.add(name)
        except Exception:
            log.debug("could not classify open models for input dispatch",
                      exc_info=True)
        return open_names

    # ---- sleep→wake sensitivity curve (M89) ------------------------------

    def on_sleep(self, now: Optional[float] = None) -> None:
        """Engage the sleep→wake sensitivity curve (the robot was told to sleep).

        Starts (or restarts) the three-phase curve: a hard lockout where no
        wake fires at all, a least-sensitive plateau, then a slow linear ramp
        back to normal. Called by the guardian's ``sleep()`` right after the
        M82 wake-word re-arm, so the curve begins the instant we go to sleep.
        Idempotent in spirit — a second sleep re-stamps the start and re-arms
        the full lockout from scratch (mirrors the detector reset on re-arm).

        ``now`` is injectable for tests; live callers pass ``time.monotonic()``
        to match the listener's ``_last_detection_ts`` / ``COOLDOWN_S`` clock.
        Safe to call from any thread (only mutates the schedule's two fields).
        """
        self._sensitivity.engage(now if now is not None else time.monotonic())

    def on_wake(self) -> None:
        """Clear the sensitivity curve — a genuine wake was accepted.

        Restores normal sensitivity immediately so the resulting session is
        never suppressed by a still-decaying curve, and so the NEXT sleep
        restarts the schedule from the top rather than resuming a partially
        ramped one. Idempotent; safe to call when never engaged. Called by the
        guardian's ``wake()`` and on every accepted wake event.
        """
        self._sensitivity.clear()

    def is_wake_locked(self, now: Optional[float] = None) -> bool:
        """True iff a wake is currently HARD-locked out by the sleep curve.

        Mirrors the in-loop HARD-LOCKOUT gate (the ``is_locked`` check around
        line 473): inside the >=10 s shut-out right after sleep, the audio path
        drops every real detection regardless of score. This public read lets
        callers that bypass the audio loop — notably the WebUI ``simulate_wake``
        verb, which routes straight to the guardian's wake handler — honour the
        SAME lockout, so a simulated wake can't wake the robot during a window a
        real audio wake never could.

        Returns False when the schedule is at rest (never engaged / cleared),
        matching :meth:`WakeSensitivitySchedule.is_locked`. NOTE this is ONLY
        the hard lockout: the least-sensitive plateau does NOT report locked
        (a score=1.0 sim clears any raised threshold, exactly like a clear real
        utterance). ``now`` is injectable for tests; live callers leave it None
        so the schedule reads ``time.monotonic()`` — the listener's own clock.
        """
        return self._sensitivity.is_locked(
            now if now is not None else time.monotonic()
        )

    @property
    def sensitivity_schedule(self) -> WakeSensitivitySchedule:
        """The shared :class:`WakeSensitivitySchedule` (read-only handle).

        Exposed for inspection/tests; mutate it only via :meth:`on_sleep` /
        :meth:`on_wake` so the engage/clear logging stays in one place.
        """
        return self._sensitivity

    def _realtime_exempt_names(self) -> frozenset[str]:
        """Models that skip the post-sleep curve for this audio block.

        Issue #88: one enabled+armed snapshot per block, then a cheap
        per-model pipeline check only when the arm is live. Never opens
        a session.
        """
        try:
            from ..conversation import realtime_guard as rg
            if not rg.realtime_test_live():
                return frozenset()
            return frozenset(
                name for name in self.model_names
                if rg.wants_realtime_chat(name)
            )
        except Exception:
            return frozenset()

    def _realtime_arm_exempt(self, name: str) -> bool:
        """True when this model should ignore the post-sleep curve because a
        realtime test is armed for it (hey_mycroft / openai pipeline)."""
        return name in self._realtime_exempt_names()

    # ---- internal --------------------------------------------------------

    OVERFLOW_REPORT_S = 5.0

    def _note_overflow(self) -> None:
        """Count and (rate-limited) log a read whose input was dropped."""
        self.overflow_count += 1
        self._overflow_unreported += 1
        now = time.monotonic()
        if now - self._overflow_reported_at >= self.OVERFLOW_REPORT_S:
            log.warning(
                "wake mic: input overflow, driver dropped audio "
                "(%d overflowed read(s) since last report, %d total)",
                self._overflow_unreported, self.overflow_count,
            )
            self._overflow_unreported = 0
            self._overflow_reported_at = now

    def _run(self) -> None:
        try:
            self._loop()
        except Exception:
            log.exception("listener thread crashed")

    @staticmethod
    def _pick_audio_device(sd_module) -> int | str | None:
        """Resolve which input device sounddevice should open.

        Precedence:
          1. Env ``REACHY_WAKE_AUDIO_DEVICE``: an integer index OR a substring
             matched (case-insensitive) against device names. Set explicitly =
             win the lottery.
          2. Auto-detect: the first device with ``max_input_channels > 0``
             whose name contains "reachymini" (the on-board Reachy Mini mic).
             Prevents the default-pipewire-with-44.1kHz-resample trap that
             yields features the wake-word detector can't classify.
          3. Fall back to ``None`` (sounddevice's default device).
        """
        override = os.environ.get("REACHY_WAKE_AUDIO_DEVICE")
        if override:
            try:
                return int(override)
            except ValueError:
                # treat as substring; matched in the scan below
                pass
        try:
            devices = sd_module.query_devices()
        except Exception:
            log.exception("could not query audio devices; using sounddevice default")
            return None
        for idx, info in enumerate(devices):
            name = (info.get("name") or "").lower()
            inputs = info.get("max_input_channels", 0)
            if inputs <= 0:
                continue
            if override and override.lower() in name:
                log.info("REACHY_WAKE_AUDIO_DEVICE matched: device=%d (%s)",
                         idx, info.get("name"))
                return idx
            if not override and "reachymini" in name:
                log.info(
                    "auto-detected reachy-mini hardware mic: device=%d (%s)",
                    idx, info.get("name"),
                )
                return idx
        return None

    def _loop(self) -> None:
        try:
            import numpy as np  # noqa: F401
            import sounddevice as sd
            # Use the library's own helper instead of MicroFrontend directly —
            # it handles 10ms-chunk buffering, samples_read accounting, AND the
            # (1, 1, N) reshape that the detector expects. We were doing this
            # by hand and getting subtle stream-alignment bugs that prevented
            # any wake detection from firing (user-reported 2026-05-17).
            from pymicro_wakeword import MicroWakeWordFeatures
        except ImportError as e:
            log.error("required lib missing: %s — listener cannot run", e)
            return

        # Load detectors only when Sleep holds the wakeword budget.
        # Active/Guard call unload_models() first so this stays empty and
        # the ~tens-of-MB TFLite pool never sits next to YOLO.
        #
        # M89 — capture each detector's BASE threshold once at load. The
        # MicroWakeWord detectors (every bundled model) expose a settable
        # ``probability_cutoff`` and fire on ``prob_mean > probability_cutoff``;
        # that attribute is the cleanest seam for the sensitivity curve — we
        # raise the detector's OWN cutoff while the curve is engaged so the
        # detector itself becomes harder to trip, and restore the captured base
        # (== effective_threshold when not engaged) otherwise. ``base_cutoff``
        # is None for detectors that don't expose a numeric cutoff (e.g. the
        # OpenWakeWord fallback, whose process_streaming yields raw floats);
        # those are gated on the yielded score directly further down.
        detectors: list[tuple[str, object, Optional[float]]] = []
        was_stop_only = self._stop_only.is_set()
        if self._models_wanted.is_set() and not was_stop_only:
            detectors = self._load_detector_pool()
            if not detectors:
                log.error(
                    "no wake models loaded successfully (tried %s) — listener exiting",
                    self.model_names,
                )
                return
            self._models_resident.set()
            log.info(
                "wake detectors active: %s", [name for name, _, _ in detectors],
            )
        else:
            log.info("wake models deferred (vision budget); mic+RMS only")

        open_names = self._classify_open_names(detectors)

        # MicroWakeWordFeatures internally owns the 10ms-chunk buffer + the
        # MicroFrontend. process_streaming(audio_bytes) is a generator that
        # yields properly-shaped (1, 1, N) numpy frames whenever enough audio
        # has accumulated. Zero or more per audio block; we pass the features
        # to micro detectors and raw PCM bytes to openWakeWord detectors (they
        # expect different input).
        features_gen = MicroWakeWordFeatures()

        # Pick the audio input device. Default to sounddevice's default (None)
        # but PREFER an explicit reachy-mini hardware mic if one is present —
        # the default is often pipewire @ 44.1 kHz which then resamples our
        # 16 kHz request, producing numerically-degenerate features that the
        # wake-word detector silently can't classify. Explicit env override:
        # REACHY_WAKE_AUDIO_DEVICE (int index or device-name substring).
        audio_device = self._pick_audio_device(sd)
        log.info("listening on device=%s @ %d Hz, blocksize=%d",
                 audio_device if audio_device is not None else "(sd default)",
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

        # M59.7 — track the disarm→arm edge so we can rebuild features_gen
        # (drop stale buffered audio) when the wake-word is re-armed.
        was_paused = False
        last_reload = float("-inf")
        try:
            with sd.InputStream(
                samplerate=self.sample_rate,
                blocksize=self.block_size,
                dtype=DTYPE,
                channels=1,
                device=audio_device,
            ) as stream:
                while not self._stop.is_set():
                    try:
                        audio, overflowed = stream.read(self.block_size)
                    except Exception:
                        # A transient mic/driver fault (PortAudioError) must not
                        # kill always-on detection. Back off briefly (no hot spin
                        # on a persistent fault; wakes immediately on stop) and
                        # retry rather than letting the loop die with no recovery.
                        log.warning("wake mic read failed; retrying", exc_info=True)
                        if self._stop.wait(0.5):
                            break
                        continue
                    if overflowed:
                        self._note_overflow()
                    # Test-only injection (off unless REACHY_TEST_MIC_INJECT_DIR).
                    audio = mic_inject.mix("wake", audio.reshape(-1)).reshape(-1, 1)
                    # Taps (#62/#63): fed from the same block, before anything
                    # else can fail. Best-effort; never break detection.
                    _ntap = self.noise_tap
                    if _ntap is not None:
                        try:
                            _ntap(ambient_noise.compute_rms(audio.flatten()))
                        except Exception:
                            log.debug("noise tap raised", exc_info=True)
                    _ftap = self.frame_tap
                    if _ftap is not None:
                        try:
                            _ftap(audio.flatten().tobytes())
                        except Exception:
                            log.debug("frame tap raised", exc_info=True)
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
                    # Stop-only owns one detector independently of the wake RAM budget.
                    stop_only = self._stop_only.is_set()
                    if stop_only != was_stop_only:
                        detectors = []
                        open_names = set()
                        self._models_resident.clear()
                        last_reload = float("-inf")
                        was_stop_only = stop_only
                        was_paused = True
                    if not self._models_wanted.is_set() and not stop_only:
                        if detectors:
                            detectors = []
                            open_names = set()
                            features_gen = MicroWakeWordFeatures()
                            self._models_resident.clear()
                            log.info(
                                "wake-word models unloaded (vision budget; "
                                "mic+RMS stay)",
                            )
                        was_paused = True
                        continue
                    if not detectors:
                        now = time.monotonic()
                        if now - last_reload < 2.0:
                            was_paused = True
                            continue
                        last_reload = now
                        names = (wakeword_registry.STOP_WORD_NAME,) if stop_only else None
                        detectors = self._load_detector_pool(names) if names else self._load_detector_pool()
                        if not detectors:
                            log.warning(
                                "wake models reload failed (tried %s) — "
                                "retrying; mic+RMS stay",
                                self.model_names,
                            )
                            was_paused = True
                            continue
                        if not stop_only:
                            self._models_resident.set()
                        features_gen = MicroWakeWordFeatures()
                        open_names = self._classify_open_names(detectors)
                        was_paused = False
                        log.info(
                            "wake detectors reloaded: %s",
                            [name for name, _, _ in detectors],
                        )
                    # M59.7 — disarmed: keep draining the stream (done above —
                    # the OS buffer won't overflow + ambient RMS stays live) but
                    # DON'T route frames to the detectors, so the wake-word
                    # can't fire during a conversation.
                    if not self._armed.is_set() and not stop_only:
                        was_paused = True
                        continue
                    # On a detection mode change, rebuild the feature generator AND
                    # reset every detector's internal streaming state.
                    #
                    # Rebuilding only the feature generator is not enough: each
                    # MicroWakeWord detector keeps its OWN probability
                    # accumulator across frames, and it sees no frames while
                    # disarmed — so its state stays frozen at whatever it was at
                    # the moment we disarmed, which is right after it fired the
                    # wake word that STARTED the conversation (a near-threshold,
                    # just-detected value). On re-arm it resumes from there and
                    # fires again within a block or two — an instant false wake.
                    # Observed live: a go_to_sleep slept the robot, sleep()
                    # re-armed the wake-word, and ~69 ms later a spurious
                    # "okay_nabu" bounced it straight back awake, so it could
                    # never stay asleep. Resetting the detectors clears that
                    # stale state so a real utterance (~0.5–1 s of audio) is
                    # required to fire.
                    if was_paused:
                        features_gen = MicroWakeWordFeatures()
                        for _name, _det, _base in detectors:
                            try:
                                _det.reset()
                            except Exception:
                                log.debug("detector %r reset on re-arm failed",
                                          _name, exc_info=True)
                        was_paused = False
                    # audio is (block_size, 1) int16; flatten to bytes for the
                    # feature generator. MicroWakeWordFeatures yields 0..N
                    # properly-shaped (1, 1, N) frames per audio block; fan
                    # each frame out to every loaded detector. The library
                    # handles 10ms-chunk buffering + samples_read accounting,
                    # which is what we were doing wrong by hand before.
                    pcm = audio.flatten().tobytes()
                    micro_frames = list(features_gen.process_streaming(pcm))
                    # Issue #88 — one realtime-arm snapshot per audio block,
                    # not once per model (and not once per feature frame).
                    now = time.monotonic()
                    exempt_names = set() if stop_only else self._realtime_exempt_names()
                    for name, detector, base_cutoff in detectors:
                        # Dispatch input by library: micro gets the feature frames
                        # (0..N per block), open gets the raw PCM block bytes.
                        inputs = [pcm] if name in open_names else micro_frames
                        arm_exempt = stop_only or name in exempt_names
                        for detector_input in inputs:
                            # M89 — sleep→wake sensitivity curve. When engaged we
                            # RAISE the detector's own probability_cutoff (the
                            # cleanest seam: MicroWakeWord fires on
                            # prob_mean > probability_cutoff) so a near-base
                            # utterance no longer trips it; effective_threshold
                            # == base_cutoff while not engaged, so this restores
                            # the original value and the detector is byte-for-byte
                            # unchanged on the default path. Clock + arm snapshot
                            # are taken once per block — same monotonic clock as
                            # the cooldown.
                            if base_cutoff is not None:
                                try:
                                    detector.probability_cutoff = (
                                        base_cutoff if arm_exempt
                                        else self._sensitivity.effective_threshold(
                                            base_cutoff, now,
                                        )
                                    )
                                except Exception:
                                    log.debug(
                                        "detector %r cutoff update failed",
                                        name, exc_info=True,
                                    )
                            try:
                                detected = detector.process_streaming(detector_input)
                            except Exception:
                                log.exception(
                                    "detector %r raised on chunk; continuing", name,
                                )
                                continue
                            # OpenWakeWord-style detectors expose no settable
                            # probability_cutoff and yield raw float scores;
                            # gate them against effective_threshold so a near-
                            # zero score (any truthy float) cannot wake the robot.
                            # When the sleep curve is NOT engaged, effective_
                            # threshold returns _DEFAULT_SCORE_BASE (0.5)
                            # unchanged — so this is the baseline OWW gate.
                            # When engaged it uses the raised sleep threshold.
                            # MicroWakeWord (every bundled model) returns a bool
                            # already gated by its own cutoff, so it is
                            # untouched by _is_score_iterable returning False.
                            if base_cutoff is None and _is_score_iterable(detected):
                                threshold = (
                                    _DEFAULT_SCORE_BASE if arm_exempt
                                    else self._sensitivity.effective_threshold(
                                        _DEFAULT_SCORE_BASE, now,
                                    )
                                )
                                detected = any(s > threshold for s in detected)
                            if not detected:
                                continue
                            # Issue #85 — drop gated words (hey_mycroft unless
                            # the realtime arm is live) before cooldown so a
                            # false trigger cannot block a sibling word.
                            if not wake_gating.accept_wake(name):
                                log.info(
                                    "WAKE ignored: %s (requires armed realtime test)",
                                    name,
                                )
                                continue
                            # M89 — HARD LOCKOUT: inside the >=10s shut-out after
                            # sleep, drop the detection unconditionally regardless
                            # of score — except the armed realtime target
                            # (hey_mycroft), which uses normal sensitivity for
                            # the arm window only. Other models stay locked.
                            if self._sensitivity.is_locked(now) and not arm_exempt:
                                log.info(
                                    "WAKE suppressed (sleep lockout): %s", name,
                                )
                                # This detector is locked; siblings still run so
                                # an armed realtime model on the same frame can
                                # fire.
                                break
                            last_detection = (
                                self._last_stop_detection_ts if stop_only else self._last_detection_ts
                            )
                            if now - last_detection < COOLDOWN_S:
                                # Another detector (or this one) just fired
                                # within the cooldown — suppress sibling hits
                                # on the same utterance.
                                break
                            if stop_only:
                                self._last_stop_detection_ts = now
                            else:
                                self._last_detection_ts = now
                            # #302 — the stop-word ends the turn via on_stop
                            # (non-LLM sleep/stop), never via the wake path.
                            if name == wakeword_registry.STOP_WORD_NAME and self.on_stop is not None:
                                log.info("STOP: %s", name)
                                try:
                                    self.on_stop(name, 1.0)
                                except Exception:
                                    log.exception("on_stop callback raised")
                                break
                            log.info("WAKE: %s", name)
                            try:
                                self.on_detected(name, 1.0)
                            except Exception:
                                log.exception("on_detected callback raised")
                            # Stop scanning further detectors for this frame —
                            # we've already fired.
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
