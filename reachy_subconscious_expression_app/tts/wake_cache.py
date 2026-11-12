"""M55.2 — pre-synthesised wake-greeting WAV cache.

The robot speaks one of a short tuple of greetings on every wake. Synthesising
them on demand via piper costs 1-3 seconds on a Pi — long enough that the
user perceives a gap between "I said the wake word" and "the robot
acknowledged me". This module pre-synthesises every greeting at guardian
startup so the executor can play them back instantly.

Two-tier storage:

  - In-memory: ``_WAKE_GREETING_CACHE: dict[(text, voice), bytes]`` — the
    fast path, hit on every wake.
  - On-disk: ``/tmp/reachy-wake-greetings/<sha1(text|voice)>.wav`` — tmpfs;
    survives a process restart within the same boot, and lets other
    processes (webui, conv app) read the cached audio if they ever want
    to.

Re-synth is triggered on persona switch (see guardian orchestrator). The
cache is cleared + repopulated; 8 entries is small enough that LRU is
overkill.

Thread safety: a single ``_LOCK`` guards the in-memory dict. The
``prebuild_wake_cache`` worker writes once per phrase; ``get_cached_wav``
is read-only after warm-up. Concurrent reads + writes are safe.
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
from pathlib import Path
from typing import Callable, Iterable, Optional

from ..core.ephemeral_paths import path_for

log = logging.getLogger("tts.wake_cache")


CACHE_DIR = path_for("wake_cache_dir")


def ack_config_fingerprint() -> str:
    """Configured wake-ack identity: network model/voice/seed, else piper.

    Used to rebuild the cache when the operator changes TTS model or seed
    (issue #159). No hosts or paths — just the knobs.
    """
    from . import engines as _eng
    from .network_config import configured_tts_model, network_seed, network_voice

    try:
        from ..core.processing_scope import tts_targets
        scoped = tts_targets()
    except Exception:
        scoped = []
    if scoped:
        t = scoped[0]
        return f"network|{t.model}|{t.voice}|{network_seed()}"
    if _eng.network_configured():
        return (
            f"network|{configured_tts_model()}|{network_voice()}|{network_seed()}"
        )
    try:
        from ..identity.personas import current_persona
        voice = current_persona().voice
    except Exception:
        voice = ""
    return f"piper|{voice or 'default'}"


def ack_config_changed(last: str | None) -> bool:
    return last != ack_config_fingerprint()


# ``key = (text, voice)``. Voice is part of the key because the same text in
# a different piper voice is a different waveform — no point falling back to
# a stale cached entry from the previous persona.
_WAKE_GREETING_CACHE: dict[tuple[str, str], bytes] = {}
_LOCK = threading.Lock()


def _cache_filename(text: str, voice: str) -> str:
    """sha1 of ``text|voice`` — deterministic + collision-proof for our N=8."""
    h = hashlib.sha1(f"{text}|{voice}".encode("utf-8")).hexdigest()
    return f"{h}.wav"


def cache_path(text: str, voice: str, base: Path | None = None) -> Path:
    """Filesystem path where the cached WAV for ``(text, voice)`` would live.

    ``base`` defaults to :data:`CACHE_DIR`; tests override it via tmp_path.
    """
    base = base or CACHE_DIR
    return base / _cache_filename(text, voice)


def get_cached_wav(
    text: str,
    voice: str,
    *,
    base: Path | None = None,
) -> Optional[bytes]:
    """Return the cached WAV bytes for ``(text, voice)`` or ``None`` on miss.

    Tries in-memory first, then falls back to the on-disk cache (and back-
    fills memory on hit) so a cache that was warmed up in a previous process
    incarnation still serves immediately.
    """
    key = (text, voice)
    with _LOCK:
        hit = _WAKE_GREETING_CACHE.get(key)
    if hit is not None:
        return hit
    # On-disk fallback: file lives even if the in-memory dict was cleared
    # (e.g. process just started + prebuild hasn't run yet but a previous
    # guardian incarnation already wrote the files in this tmpfs boot).
    p = cache_path(text, voice, base=base)
    try:
        if p.exists():
            data = p.read_bytes()
            with _LOCK:
                _WAKE_GREETING_CACHE[key] = data
            return data
    except Exception:
        log.debug("wake-cache disk read failed for %s", p, exc_info=True)
    return None


def clear_cache(*, base: Path | None = None) -> None:
    """Drop in-memory entries + delete on-disk WAVs.

    Called on persona switch so the next prebuild starts from a clean slate.
    Failures to unlink individual files are logged + skipped — we don't want
    a stale leftover WAV to abort the re-synth.
    """
    with _LOCK:
        _WAKE_GREETING_CACHE.clear()
    d = base or CACHE_DIR
    try:
        if d.exists():
            for f in d.iterdir():
                try:
                    f.unlink()
                except Exception:
                    log.debug("wake-cache unlink failed for %s", f, exc_info=True)
    except Exception:
        log.debug("wake-cache clear iterate failed for %s", d, exc_info=True)


def _store(text: str, voice: str, wav_bytes: bytes, *, base: Path | None = None) -> Path:
    """Write WAV bytes to memory + disk. Returns the on-disk path."""
    key = (text, voice)
    with _LOCK:
        _WAKE_GREETING_CACHE[key] = wav_bytes
    d = base or CACHE_DIR
    d.mkdir(parents=True, exist_ok=True)
    p = d / _cache_filename(text, voice)
    # Atomic-ish write so a concurrent reader can't see a half-written file.
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_bytes(wav_bytes)
    os.replace(tmp, p)
    return p


def prebuild_wake_cache(
    phrases: Iterable[str],
    voice: str,
    *,
    synth_fn: Callable[[str, str], Optional[Path]],
    base: Path | None = None,
) -> dict[tuple[str, str], Path]:
    """Synthesise every phrase under ``voice`` and stash the result.

    ``synth_fn(text, voice)`` should return a path to a WAV file (the piper
    engine's ``synthesize_to_wav`` matches this shape after binding voice).
    A return of ``None`` (or an exception) is logged + skipped without
    aborting the rest — one bad phrase shouldn't kill the warm-up.

    Returns a dict ``(text, voice) -> on-disk Path`` for the successfully
    cached entries. Used by tests and the guardian's startup hook.
    """
    out: dict[tuple[str, str], Path] = {}
    ok = 0
    failed = 0
    for text in phrases:
        try:
            wav_path = synth_fn(text, voice)
        except Exception:
            log.exception("wake-cache prebuild: synth raised for text=%r voice=%r",
                          text, voice)
            failed += 1
            continue
        if wav_path is None:
            log.warning("wake-cache prebuild: synth returned None for text=%r voice=%r",
                        text, voice)
            failed += 1
            continue
        try:
            data = Path(wav_path).read_bytes()
        except Exception:
            log.exception("wake-cache prebuild: could not read synth output %s",
                          wav_path)
            failed += 1
            continue
        # Some piper voices silently produce a 0-byte WAV for short
        # interjections like "Hmm?" — refuse to cache silence so the
        # executor's miss-path falls through to live synth instead.
        if not data:
            log.warning(
                "wake-cache prebuild: empty WAV for text=%r voice=%r — skipping",
                text, voice,
            )
            failed += 1
            continue
        try:
            stored = _store(text, voice, data, base=base)
        except Exception:
            log.exception("wake-cache prebuild: store failed for text=%r voice=%r",
                          text, voice)
            failed += 1
            continue
        out[(text, voice)] = stored
        ok += 1
        log.info("wake-cache prebuilt %r voice=%s -> %s (%d bytes)",
                 text, voice, stored.name, len(data))
    log.info("wake-cache prebuild done: %d ok, %d failed (voice=%s)",
             ok, failed, voice)
    return out


def cached_keys() -> list[tuple[str, str]]:
    """Snapshot of currently-cached ``(text, voice)`` keys. For diagnostics."""
    with _LOCK:
        return list(_WAKE_GREETING_CACHE.keys())


def ensure_cached(
    phrases: Iterable[str],
    voice: str,
    *,
    synth_fn: Callable[[str, str], Optional[Path]],
    base: Path | None = None,
) -> dict[tuple[str, str], Path]:
    """Like :func:`prebuild_wake_cache` but skips phrases already on disk.

    Used by the guard-alert bank so a phrase-set edit only re-synths the
    new lines and never wipes wake greetings.
    """
    missing = [
        p for p in phrases
        if p and get_cached_wav(p, voice, base=base) is None
    ]
    if not missing:
        return {}
    return prebuild_wake_cache(missing, voice, synth_fn=synth_fn, base=base)
