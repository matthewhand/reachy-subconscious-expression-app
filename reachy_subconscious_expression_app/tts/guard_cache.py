"""Pre-synth the finite guard-alert phrase bank into the wake WAV cache.

Piper on the Pi is 1–3 s per sentence. Lock-on cannot wait for that next
to YOLO, so the indoor-security lines (and the enter/exit/all-clear
lines) are synthesised at boot and re-checked just before guard engage.

The vision model only picks boolean flags; the spoken line is always one
of these canned phrases. A fingerprint of (voice + phrase set) detects
when the operator (or a code change) edited the bank so we re-synth
*missing* entries without wiping wake greetings.
"""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Callable, Iterable, Optional

from . import wake_cache as wc

log = logging.getLogger("tts.guard_cache")

# Indoor flag combos → compose_alert_line. person is implied by the others.
_ALERT_COMBOS: tuple[tuple[str, ...], ...] = (
    ("person",),
    ("person", "holding_weapon"),
    ("person", "multiple_people"),
    ("person", "holding_weapon", "multiple_people"),
)

# Spoken on every enter / exit / track-lost, not just lock-on.
FIXED_GUARD_LINES: tuple[str, ...] = (
    "Entering guard mode. I'll keep watch.",
    "Leaving guard mode.",
    "All clear. Returning to patrol.",
)

_FP_NAME = "guard-phrases.sha1"


def cached_alert_phrases() -> tuple[str, ...]:
    """The current finite spoken bank (deduped, order-stable)."""
    from ..guard.vision_llm import compose_alert_line

    seen: set[str] = set()
    out: list[str] = []
    for combo in _ALERT_COMBOS:
        line = (compose_alert_line(list(combo)) or "").strip()
        if line and line not in seen:
            seen.add(line)
            out.append(line)
    for line in FIXED_GUARD_LINES:
        if line not in seen:
            seen.add(line)
            out.append(line)
    extra = _operator_announce_text()
    if extra and extra not in seen:
        out.append(extra)
    return tuple(out)


def _operator_announce_text() -> str:
    """Optional canned override from guard settings (may be empty)."""
    try:
        from ..guard import settings as gs
        getter = getattr(gs, "detection_announce_text", None)
        if callable(getter):
            return str(getter() or "").strip()
        raw = gs._load().get("detection_announce_text")  # noqa: SLF001
        return str(raw or "").strip()
    except Exception:
        return ""


def fingerprint(phrases: Iterable[str], voice: str) -> str:
    """Stable hash of voice + phrase set (order-independent)."""
    blob = voice.strip() + "\0" + "\n".join(sorted({p.strip() for p in phrases if p}))
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()


def _fp_path(base: Path | None = None) -> Path:
    return (base or wc.CACHE_DIR) / _FP_NAME


def read_stored_fingerprint(*, base: Path | None = None) -> str:
    try:
        raw = _fp_path(base).read_text("utf-8").strip()
    except OSError:
        return ""
    # Tolerate a leftover JSON blob from an earlier draft.
    if raw.startswith("{"):
        try:
            return str(json.loads(raw).get("sha1") or "")
        except Exception:
            return ""
    return raw


def write_stored_fingerprint(fp: str, *, base: Path | None = None) -> None:
    path = _fp_path(base)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(fp + "\n", encoding="utf-8")
        tmp.replace(path)
    except Exception:
        log.debug("guard-cache: fingerprint write failed", exc_info=True)


def missing_phrases(
    phrases: Iterable[str], voice: str, *, base: Path | None = None,
) -> list[str]:
    """Phrases with no in-memory or on-disk WAV for ``voice``."""
    return [
        p for p in phrases
        if p and wc.get_cached_wav(p, voice, base=base) is None
    ]


def phrases_changed(voice: str, *, base: Path | None = None) -> bool:
    """True if the current bank/voice does not match the last successful build."""
    phrases = cached_alert_phrases()
    return fingerprint(phrases, voice) != read_stored_fingerprint(base=base)


def ensure_cached(
    phrases: Iterable[str],
    voice: str,
    *,
    synth_fn: Callable[[str, str], Optional[Path]],
    base: Path | None = None,
) -> dict[tuple[str, str], Path]:
    """Synth only the phrases that are not already cached. Never wipes hits."""
    want = tuple(p for p in phrases if p)
    missing = missing_phrases(want, voice, base=base)
    if missing:
        log.info("guard-cache: synth %d missing phrase(s) voice=%s",
                 len(missing), voice)
    built = wc.ensure_cached(want, voice, synth_fn=synth_fn, base=base)
    still = missing_phrases(want, voice, base=base)
    if not still:
        write_stored_fingerprint(fingerprint(want, voice), base=base)
    return built
