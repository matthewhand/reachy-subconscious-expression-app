"""Intro / attention / content-animation gesture logic + the M20.7 source &
voice helpers.

Split out of the M20 god-module (M52 refactor) — PURE re-org, no behaviour
change. Covers:
  * M20.7 — remote-source detection, intro label, intro-flag resolution,
            piper-voice validation.
  * M20.10 — pre-announce wind-up gesture (intro attention pool) + the
             `INTRO_POOL_MODE_FILE` toggle.
  * M20.13 — animated body during notification delivery
             (opener/body/closer sequence + closer pools).

`INTRO_POOL_MODE_FILE` is re-exported on the package; `_intro_pool_mode_file()`
reads it back through the package object so the existing
`monkeypatch.setattr(notif_mod, "INTRO_POOL_MODE_FILE", p)` tests keep working.
"""

from __future__ import annotations

import os
from pathlib import Path

from .models import NotificationClassification, NotificationRequest, effective_urgency, log
from ..core.state_paths import persistent_path as _persistent_path


def _pkg():
    """Lazy package handle so `monkeypatch.setattr(notif_mod,
    "INTRO_POOL_MODE_FILE", p)` is observed at call time."""
    import reachy_subconscious_expression_app.notifications as _n
    return _n


# ---- M20.10 — pre-announce wind-up gesture (intro attention pool) --------
#
# Before M20.10, the espeak intro desire's primitive was hardcoded to
# `thoughtful1`. M20.10 turns that into a SOURCE-SHAPED choice so the body
# language says "I have something to tell you" *before* the voice does —
# attentive1 for an agent message, curious1 for an HA event, etc.
#
# A file-backed toggle at `/tmp/reachy-intro-pool-mode` controls how the
# pool is consumed:
#   "fixed"        → always use INTRO_FIXED_PRIMITIVE (M20.7 behaviour).
#   "by_source"    → pick the source-mapped pool's first entry (default).
#   "random_pool"  → pick a random entry from the union of all pools.
# Missing file / unreadable / unknown value → defaults to "by_source".
#
# The drainer stays single-threaded inside the subconscious process; this
# toggle is a tiny IPC so the WebUI (a separate process) can flip it. Same
# pattern as the M20.8 quiet-mode + M20.9 batch-summary-llm toggles above.

# Fallback primitive when a source isn't mapped or the chosen primitive
# turns out not to be in the live registry. `attentive1` is a calm, neutral
# attention-getter — confirmed present by the M3+M4 registry sweep
# (2026-05-16). `serious1` is NOT in the live emotions library (per the
# same sweep), so `system:` falls back to `attentive1` here.
INTRO_FALLBACK_PRIMITIVE = "attentive1"

# Backwards-compat constant: M20.7 hardcoded `thoughtful1`. The "fixed"
# pool mode preserves that exact behaviour.
INTRO_FIXED_PRIMITIVE = "thoughtful1"

# M20.10.1 — sender-shaped intro pool. Source prefix → ordered list of
# attention primitives. ALL names are validated against the live registry
# at choose-time; unknowns fall back to INTRO_FALLBACK_PRIMITIVE so the
# drainer never blocks on a missing primitive.
INTRO_ATTENTION_POOL: dict[str, list[str]] = {
    "agent":   ["attentive1"],
    "ha":      ["curious1"],
    "mcp":     ["curious1"],
    "rss":     ["thoughtful1"],
    "weather": ["thoughtful1"],
    # `serious1` doesn't exist in the live emotions library (M3+M4 sweep);
    # the closest in-spirit primitive that does exist is `attentive1`.
    "system":  ["attentive1"],
    "remote":  ["attentive1"],
}

INTRO_POOL_MODE_FILE = _persistent_path(
    "REACHY_INTRO_POOL_MODE_FILE", "intro-pool-mode"
)
INTRO_POOL_MODES = ("fixed", "by_source", "random_pool")
DEFAULT_INTRO_POOL_MODE = "by_source"


def _intro_pool_mode_file() -> Path:
    """Indirection so tests can monkeypatch INTRO_POOL_MODE_FILE."""
    return getattr(_pkg(), "INTRO_POOL_MODE_FILE", INTRO_POOL_MODE_FILE)


def intro_pool_mode_active() -> str:
    """Return the active intro-pool mode ("fixed" / "by_source" / "random_pool").

    Missing file, unreadable, or unrecognised value → DEFAULT_INTRO_POOL_MODE
    ("by_source"). Trailing whitespace and case are tolerated.
    """
    p = _intro_pool_mode_file()
    if not p.exists():
        return DEFAULT_INTRO_POOL_MODE
    try:
        raw = p.read_text().strip().lower()
    except Exception:
        return DEFAULT_INTRO_POOL_MODE
    if raw in INTRO_POOL_MODES:
        return raw
    return DEFAULT_INTRO_POOL_MODE


def set_intro_pool_mode(mode: str) -> str:
    """Write the chosen mode to the toggle file (creating parents).

    Unknown values are rejected with a ValueError so the UI can show an
    error instead of silently accepting garbage. Returns the persisted
    mode for callers that want to echo it back.
    """
    mode_l = (mode or "").strip().lower()
    if mode_l not in INTRO_POOL_MODES:
        raise ValueError(
            f"intro_pool_mode must be one of {INTRO_POOL_MODES}; got {mode!r}"
        )
    p = _intro_pool_mode_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as _f:
        _f.write(mode_l)
        _f.flush()
        os.fsync(_f.fileno())
    tmp.replace(p)
    return mode_l


def clear_intro_pool_mode() -> bool:
    """Delete the toggle file, reverting to the default. Returns True iff
    a file was actually removed."""
    p = _intro_pool_mode_file()
    if not p.exists():
        return False
    try:
        p.unlink()
        return True
    except FileNotFoundError:
        return False


def _source_prefix(source: str | None) -> str | None:
    """Map a notification source string to its INTRO_ATTENTION_POOL key.

    Inputs use a colon separator (`ha:binary_sensor.front_door`,
    `agent:hermes`, etc.). Bare sources (no colon) return None so the
    drainer falls back to INTRO_FALLBACK_PRIMITIVE.
    """
    if not source:
        return None
    if ":" not in source:
        return None
    prefix = source.split(":", 1)[0].strip().lower()
    return prefix or None


def _pick_intro_primitive(req: NotificationRequest, registry) -> str | None:
    """M20.10 — pick the intro desire's primitive per the active pool mode.

    Resolution:
      - "fixed"       → INTRO_FIXED_PRIMITIVE if present, else fallback.
      - "by_source"   → INTRO_ATTENTION_POOL[prefix][0] if present, else
                        fallback. Unknown prefix → fallback.
      - "random_pool" → recency-weighted pick (M66) from the deduped union
                        of all pool entries that exist in the registry,
                        else fallback.

    Returns None ONLY if every candidate (chosen + fallback) is absent from
    the live registry — in that case the caller emits an intro desire with
    no primitive (the espeak line still plays).
    """
    all_p = registry.all()

    def _alive(name: str | None) -> str | None:
        return name if name and name in all_p else None

    mode = intro_pool_mode_active()

    if mode == "fixed":
        return _alive(INTRO_FIXED_PRIMITIVE) or _alive(INTRO_FALLBACK_PRIMITIVE)

    if mode == "random_pool":
        import random
        union: list[str] = []
        seen: set[str] = set()
        for names in INTRO_ATTENTION_POOL.values():
            for n in names:
                if n not in seen and n in all_p:
                    seen.add(n)
                    union.append(n)
        if union:
            # M66 — recency-weighted draw over the union (was uniform).
            # "fixed" and "by_source" stay deterministic on purpose: the
            # operator chose those modes FOR predictability.
            from ..expression.recency import weighted_pick
            return weighted_pick(union) or random.choice(union)
        return _alive(INTRO_FALLBACK_PRIMITIVE)

    # default / "by_source"
    prefix = _source_prefix(req.source)
    if prefix is not None:
        for name in INTRO_ATTENTION_POOL.get(prefix, []):
            alive = _alive(name)
            if alive:
                return alive
    return _alive(INTRO_FALLBACK_PRIMITIVE)


# ---- M20.13 — animated body during notification delivery -----------------
#
# Today the content desire picks ONE primitive and the body freezes for the
# 5-30s of TTS playback. M20.13 replaces that with a 3-stage primitive
# sequence cued to the TTS clip:
#
#   opener (~2s)  — attention-pool pick (same per-source pool M20.10 uses
#                   for the intro desire). Re-uses the existing toggle so
#                   user preferences flow through.
#   body   (~2-3s)— mood-matched emotion from `pool_for_mood(category)`
#                   (same picker M20.11 uses today).
#   closer (~2s)  — resolution gesture from a small "settle" pool. Critical
#                   urgency picks from a stricter pool instead of the gentle
#                   settle so an emergency announcement doesn't end with a
#                   reassuring nod.
#
# Sequencing semantics (enforced in motion_executor when len(primitives)>1):
#   * TTS finishes BEFORE sequence completes → current stage finishes then
#     stops (no mid-primitive truncation — looks jerky).
#   * TTS finishes AFTER sequence → closer HOLDS (we wait for aplay on the
#     final stage; no re-loop because re-looping feels neurotic).
#   * No two adjacent same primitive: diversity guard re-rolls once with a
#     same-name exclusion; accepts after one re-roll to bound work.
#
# Env opt-outs:
#   * REACHY_NOTIFY_ANIM_OFF=1   → legacy single-primitive behaviour.
#   * REACHY_NOTIFY_ANIM_MAX_STAGES=N (default 3) → caps stages. N=1 is
#     effectively the same as ANIM_OFF.

# Gentle resolution-gesture pool (used for non-critical content). Ordered:
# preferred first, fall-throughs after. All names validated against the
# live registry at pick-time; absent names are skipped silently.
NOTIFY_CLOSER_POOL: list[str] = ["nod1", "settle1", "welcoming1", "thoughtful1"]

# Stricter closer for `critical` urgency notifications. We don't want a
# smoke-alarm announcement to end with a gentle "settle1" — picks something
# that keeps the body on-watch through the end of the utterance.
NOTIFY_CLOSER_POOL_CRITICAL: list[str] = ["attentive1", "irritated1", "surprised1"]

# Defence-in-depth fallback if neither pool has a live primitive: use the
# same ultimate fallback the intro picker uses, so the body still moves.
NOTIFY_CLOSER_FALLBACK: str = "thoughtful1"


def _notify_anim_off() -> bool:
    """REACHY_NOTIFY_ANIM_OFF=1 (or true/yes/on) → revert to single-primitive
    legacy behaviour. Anything else (including unset) → animated."""
    import os
    raw = (os.environ.get("REACHY_NOTIFY_ANIM_OFF") or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def _notify_anim_max_stages() -> int:
    """REACHY_NOTIFY_ANIM_MAX_STAGES caps the sequence length. Default 3.
    Values <1 are clamped to 1; non-integer values fall back to the default."""
    import os
    raw = (os.environ.get("REACHY_NOTIFY_ANIM_MAX_STAGES") or "").strip()
    if not raw:
        return 3
    try:
        n = int(raw)
    except ValueError:
        return 3
    return max(1, n)


def _pick_closer_primitive(urgency: str | None, registry,
                            avoid: str | None = None) -> str | None:
    """Pick the resolution-gesture primitive for the content desire.

    Critical urgency picks from NOTIFY_CLOSER_POOL_CRITICAL; everything else
    uses NOTIFY_CLOSER_POOL. `avoid` is the name picked for the previous
    (body) stage — we skip it on the first pass so adjacent stages don't
    duplicate. If the entire pool collapses to the avoided name, we accept
    it (per spec: re-roll ONCE, then accept).

    Returns None only when BOTH the chosen pool and the fallback are absent
    from the live registry — caller then drops the closer stage.
    """
    all_p = registry.all()
    pool = (
        NOTIFY_CLOSER_POOL_CRITICAL
        if urgency == "critical"
        else NOTIFY_CLOSER_POOL
    )
    # First pass: prefer pool entries that exist AND differ from `avoid`.
    for name in pool:
        if name in all_p and name != avoid:
            return name
    # Re-roll: every live pool entry equals `avoid` — accept it (still better
    # than dropping the closer stage entirely).
    for name in pool:
        if name in all_p:
            return name
    # Fallback (also subject to the same accept-if-equal rule).
    if NOTIFY_CLOSER_FALLBACK in all_p:
        return NOTIFY_CLOSER_FALLBACK
    return None


def _build_content_primitive_sequence(
    req: NotificationRequest,
    classified: NotificationClassification,
    *,
    body_prim: str | None,
) -> list[str]:
    """M20.13 — assemble the [opener, body, closer] primitive list for the
    content desire.

    `body_prim` is the mood-matched primitive the caller has already chosen
    (per M20.11). We tuck the opener BEFORE it and a closer AFTER, dropping
    any stage whose primitive collapses to None.

    Honours REACHY_NOTIFY_ANIM_OFF and REACHY_NOTIFY_ANIM_MAX_STAGES so
    legacy users can pin the old single-primitive behaviour. Returns
    `[body_prim]` (or `[]`) when animation is disabled, matching pre-M20.13.
    """
    from ..expression.primitives import default_registry

    # Legacy mode: just return the body primitive (or empty), no opener/closer.
    if _notify_anim_off():
        return [body_prim] if body_prim else []

    max_stages = _notify_anim_max_stages()
    if max_stages <= 1:
        return [body_prim] if body_prim else []

    reg = default_registry()

    # Opener — re-use the M20.10 intro picker so user toggles (fixed /
    # by_source / random_pool) flow through to the content sequence too.
    opener = _pick_intro_primitive(req, reg)
    # Diversity guard: if opener == body, re-roll the opener against the
    # source pool excluding the body. Falls back to attentive1 if every
    # candidate collides; per spec we then accept the dupe rather than
    # dropping the stage.
    if opener and body_prim and opener == body_prim:
        opener = _reroll_opener_excluding(req, reg, exclude=body_prim) or opener

    seq: list[str] = []
    if opener:
        seq.append(opener)
    if body_prim:
        seq.append(body_prim)

    if max_stages >= 3:
        urgency = effective_urgency(
            req.urgency,
            classified.urgency if classified else None,
        )
        closer = _pick_closer_primitive(urgency, reg, avoid=body_prim)
        if closer:
            seq.append(closer)

    # Final adjacent-dedupe sweep: in the (rare) case the body stage was
    # absent and opener/closer ended up identical (or pool reorder produced
    # adjacents), collapse adjacent dupes by dropping the later occurrence.
    deduped: list[str] = []
    for name in seq:
        if deduped and deduped[-1] == name:
            continue
        deduped.append(name)
    return deduped


def _reroll_opener_excluding(
    req: NotificationRequest, registry, *, exclude: str,
) -> str | None:
    """Pick an opener that is NOT `exclude`. Walks the same per-source pool
    the intro picker uses, then falls back to the union of all pools, then
    to INTRO_FALLBACK_PRIMITIVE. Returns None if every candidate matches
    `exclude` (caller will then accept the dupe per the diversity-guard
    spec)."""
    all_p = registry.all()
    prefix = _source_prefix(req.source)
    if prefix is not None:
        for name in INTRO_ATTENTION_POOL.get(prefix, []):
            if name != exclude and name in all_p:
                return name
    # Union pass — any pool entry that differs from `exclude`.
    seen: set[str] = set()
    for names in INTRO_ATTENTION_POOL.values():
        for n in names:
            if n in seen:
                continue
            seen.add(n)
            if n != exclude and n in all_p:
                return n
    if INTRO_FALLBACK_PRIMITIVE != exclude and INTRO_FALLBACK_PRIMITIVE in all_p:
        return INTRO_FALLBACK_PRIMITIVE
    return None


# M20.7 — prefixes that mark a notification source as "remote" (i.e. not
# the robot's own internal subsystems). Remote sources auto-get the espeak
# intro line; internal sources don't.
_REMOTE_SOURCE_PREFIXES = (
    "ha:", "agent:", "mcp:", "rss:", "weather:", "system:", "remote:",
)
_INTERNAL_SOURCES = {"narrator", "reaction", "ambient", "rest", ""}


def _is_remote_source(source: str | None) -> bool:
    """M20.7 — True iff the source string identifies a remote/external
    sender that should get the two-step espeak-intro + piper-content
    delivery by default.

    Remote: starts with one of `_REMOTE_SOURCE_PREFIXES` (ha:, agent:,
    mcp:, rss:, weather:, system:, remote:).
    Internal: bare names like `narrator`, `reaction`, `ambient`, `rest`,
    `""`, or `None`. These default to no intro.
    """
    if not source:
        return False
    if source in _INTERNAL_SOURCES:
        return False
    return source.startswith(_REMOTE_SOURCE_PREFIXES)


def _intro_label(req: NotificationRequest) -> str:
    """M20.7 — short friendly label for the espeak intro line.

    Resolution order:
      1. `req.title` if set (truncated to ~30 chars).
      2. source `ha:<entity_id>` → "Home Assistant <entity-domain words>".
         e.g. `ha:binary_sensor.front_door` → "Home Assistant front door".
      3. source `agent:<name>` → "Agent <Name>" (titlecased).
      4. source `mcp:<bridge>` → the bridge name.
      5. fall back to the source verbatim, or "remote" if empty.
    """
    if req.title:
        t = req.title.strip()
        return t if len(t) <= 30 else t[:30].rstrip()
    src = req.source or ""
    if src.startswith("ha:"):
        rest = src[3:]
        # Strip the entity domain prefix (binary_sensor.front_door → front_door)
        if "." in rest:
            rest = rest.split(".", 1)[1]
        # Underscores → spaces for spoken naturalness
        spoken = rest.replace("_", " ").strip()
        return f"Home Assistant {spoken}" if spoken else "Home Assistant"
    if src.startswith("agent:"):
        name = src[len("agent:"):].strip()
        return f"Agent {name.title()}" if name else "Agent"
    if src.startswith("mcp:"):
        bridge = src[len("mcp:"):].strip()
        return bridge or "MCP bridge"
    return src or "remote"


def _resolve_intro_flag(req: NotificationRequest) -> bool:
    """M20.7 — apply the three-state semantics for `req.intro`.

    Explicit True/False wins. None → True iff `_is_remote_source(req.source)`.
    """
    if req.intro is not None:
        return bool(req.intro)
    return _is_remote_source(req.source)


def _validate_piper_voice(voice: str | None) -> str | None:
    """M20.7 — return `voice` if it's in the piper catalog, else None +
    log a warning. None inputs pass through silently."""
    if not voice:
        return None
    try:
        from ..tts.engines import PIPER_VOICES
    except Exception as e:
        log.warning("piper voice validation: can't import catalog (%s); "
                    "passing voice=%r through unchanged", e, voice)
        return voice
    if voice in PIPER_VOICES:
        return voice
    log.warning("piper voice %r is not in the catalog (%s); falling back "
                "to engine default", voice, ", ".join(PIPER_VOICES))
    return None
