"""Primitive registry — single source of truth for the dance + emotion catalog.

Subconscious thread owns one instance; conscious thread queries it only via
the discovery tools (`list_dances()`, `list_emotions()`).

We do NOT bake the catalog into the chat system prompt — token cost is high
and the catalog changes when libraries update. The LLM calls discovery tools
when (and only when) it wants explicit primitive names.
"""

from __future__ import annotations

import logging
import random
from dataclasses import dataclass
from typing import Iterable, Literal

log = logging.getLogger("primitives")

PrimitiveKind = Literal["dance", "emotion"]


@dataclass(frozen=True)
class Primitive:
    """A single motion primitive entry."""
    kind: PrimitiveKind
    name: str
    description: str
    # duration_s is best-effort — emotions return the recorded length;
    # dances are procedural so we use a sensible default until played.
    duration_s: float


# Hand-written intent→primitive mapping. Rule table v1 per DESIGN.md M4
# decision. Each entry is (intent, prosody) → list of candidate primitive
# names. The subconscious calls pick_for_intent(); it filters the candidates
# by what's actually in the registry and draws one at random, weighted by
# M66 recency (recently/frequently played candidates are deprioritised).
#
# Prosody=None means "any prosody". When a specific prosody match exists it
# wins over the None fallback.
INTENT_TO_PRIMITIVES: dict[tuple[str, str | None], list[str]] = {
    # acknowledge — short, affirmative
    ("acknowledge", None): ["understanding1", "understanding2", "yes1", "uh_huh_tilt"],
    ("acknowledge", "warm"): ["understanding2", "yes1"],
    ("acknowledge", "terse"): ["yeah_nod", "uh_huh_tilt"],

    # answer — declarative finished
    ("answer", None): ["understanding1", "yes1", "helpful1"],

    # greet — hello
    ("greet", None): ["welcoming1", "welcoming2", "helpful1"],
    ("greet", "energetic"): ["welcoming1", "enthusiastic1"],
    ("greet", "warm"): ["welcoming2", "helpful1"],

    # decline — saying no
    ("decline", None): ["no1", "no_sad1", "displeased1", "displeased2"],
    ("decline", "energetic"): ["no_excited1", "displeased1"],
    ("decline", "terse"): ["no1"],
    ("decline", "serious"): ["displeased2", "no_sad1"],

    # clarify — asking back
    ("clarify", None): ["inquiring1", "inquiring2", "inquiring3", "confused1", "incomprehensible2"],
    ("clarify", "terse"): ["inquiring3"],

    # alert — surprise / sudden
    ("alert", None): ["surprised1", "surprised2", "fear1"],
    # Was ["alert", "irritated1"] — "alert" is not a primitive name in the
    # live reachy-mini-emotions-library. `attentive1` is the closest live
    # match for "serious + on-watch" (vigilant posture).
    ("alert", "serious"): ["attentive1", "irritated1"],

    # amused — laughing, playful
    ("amused", None): ["laughing1", "laughing2", "cheerful1", "dance1"],
    ("amused", "energetic"): ["laughing1", "dance1", "dance3", "enthusiastic1"],
    ("amused", "warm"): ["cheerful1", "laughing2", "helpful1"],

    # curious — looking around
    ("curious", None): ["curious1", "inquiring2", "thoughtful1", "thoughtful2"],
    ("curious", "calm"): ["thoughtful1", "thoughtful2"],

    # calm — neutral, low-energy resting
    ("calm", None): ["serenity1", "calming1", "indifferent1", "attentive1"],
    ("calm", "calm"): ["serenity1", "calming1"],
}

# Hard-coded fallback if nothing in the table matches the live registry.
# Should be a primitive everyone has (verified at startup).
ULTIMATE_FALLBACK = "yeah_nod"


# Default duration_s for a dance (procedural; real duration is move-dependent).
_DEFAULT_DANCE_DURATION_S = 3.0


def _load_emotions_from_hf_cache() -> dict[str, Primitive]:
    """Filesystem fallback when ``RecordedMoves`` cannot import/load.

    Scans the HuggingFace hub cache for ``*.json`` move files in the
    reachy-mini-emotions-library snapshots (same layout the SDK uses).
    """
    import json
    from pathlib import Path

    try:
        from .animation_audio import _emotions_dataset_roots
        roots = _emotions_dataset_roots()
    except Exception:
        roots = []
    result: dict[str, Primitive] = {}
    for root in roots:
        for base in (root, root / "data"):
            if not base.is_dir():
                continue
            for j in base.glob("*.json"):
                name = j.stem
                if name in result:
                    continue
                desc, dur = "", 2.0
                try:
                    data = json.loads(j.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        desc = str(data.get("description") or data.get("name") or "")
                        # Common shapes: duration seconds, or frames/list length
                        if "duration" in data:
                            dur = float(data["duration"])
                        elif isinstance(data.get("frames"), list):
                            dur = max(0.5, len(data["frames"]) / 30.0)
                except Exception:
                    pass
                result[name] = Primitive(
                    kind="emotion", name=name, description=desc, duration_s=dur,
                )
        if result:
            break  # first non-empty snapshot wins
    if result:
        log.info("loaded %d emotions from HF cache filesystem fallback", len(result))
    else:
        log.warning("emotion filesystem fallback found no moves")
    return result


def _recency_choice(candidates: list[str], rng) -> str:
    """M66 — one recency-weighted draw from ``candidates``.

    Recently/frequently played names get a decayed weight (see recency.py)
    so the subconscious stops looping the same primitive; weighted-RANDOM,
    never argmax, and never a hard exclusion (a pool of one still fires).
    Any failure in the recency layer degrades to the historical uniform
    ``rng.choice`` so a broken store can never break a pick.
    """
    try:
        from .recency import default_store
        pick = default_store().weighted_choice(candidates, rng=rng)
        if pick is not None:
            return pick
    except Exception:
        log.debug("recency-weighted choice failed; uniform fallback",
                  exc_info=True)
    return rng.choice(candidates)


class PrimitiveRegistry:
    """Wraps the dance + emotion libraries with a uniform interface."""

    def __init__(
        self,
        dances: dict[str, Primitive] | None = None,
        emotions: dict[str, Primitive] | None = None,
    ) -> None:
        # Allow injection for tests; otherwise lazy-load from real libraries.
        self._dances = dances
        self._emotions = emotions

    # ---- loading ---------------------------------------------------------

    def _load_dances(self) -> dict[str, Primitive]:
        if self._dances is not None:
            return self._dances
        try:
            from reachy_mini_dances_library.collection.dance import AVAILABLE_MOVES
        except ImportError as e:
            log.warning("dance library import failed: %s; registry will be empty", e)
            self._dances = {}
            return self._dances
        result: dict[str, Primitive] = {}
        for name, (_func, _params, meta) in AVAILABLE_MOVES.items():
            desc = (meta or {}).get("description", "")
            result[name] = Primitive(
                kind="dance", name=name, description=desc,
                duration_s=_DEFAULT_DANCE_DURATION_S,
            )
        self._dances = result
        log.info("loaded %d dances", len(result))
        return result

    def _load_emotions(self) -> dict[str, Primitive]:
        if self._emotions is not None:
            return self._emotions
        # reachy_mini 1.8 + huggingface_hub 0.24: RecordedMoves import needs a
        # missing error symbol — install the compat shim first.
        try:
            from .hf_hub_compat import ensure_local_entry_not_found
            ensure_local_entry_not_found()
        except Exception:
            log.debug("hf_hub_compat shim skipped", exc_info=True)
        try:
            from reachy_mini.motion import recorded_move as _rm  # noqa: F401
            from .recorded_moves_cache import get_recorded_moves
        except ImportError as e:
            log.warning("emotion library import failed: %s; trying filesystem cache", e)
            self._emotions = _load_emotions_from_hf_cache()
            return self._emotions
        try:
            moves = get_recorded_moves("pollen-robotics/reachy-mini-emotions-library")
            names = moves.list_moves()
        except Exception as e:
            log.warning("emotion library load failed: %s; trying filesystem cache", e)
            self._emotions = _load_emotions_from_hf_cache()
            return self._emotions
        result: dict[str, Primitive] = {}
        for n in names:
            try:
                rec = moves.get(n)
                desc = rec.description or ""
                # The recorded move has duration via len()/sample-rate; SDK
                # exposes it as `duration` attr on some versions; fall back.
                dur = float(getattr(rec, "duration", 2.0))
            except Exception as e:
                log.warning("emotion %r metadata load failed: %s", n, e)
                desc, dur = "", 2.0
            result[n] = Primitive(kind="emotion", name=n, description=desc, duration_s=dur)
        self._emotions = result
        log.info("loaded %d emotions", len(result))
        return result

    # ---- public API ------------------------------------------------------

    def dances(self) -> dict[str, Primitive]:
        return self._load_dances()

    def emotions(self) -> dict[str, Primitive]:
        return self._load_emotions()

    def all(self) -> dict[str, Primitive]:
        return {**self._load_dances(), **self._load_emotions()}

    def get(self, name: str) -> Primitive | None:
        return self.all().get(name)

    def validate_name(self, kind: PrimitiveKind, name: str) -> bool:
        if kind == "dance":
            return name in self._load_dances()
        if kind == "emotion":
            return name in self._load_emotions()
        return False

    def pick_for_intent(
        self,
        intent: str,
        prosody: str | None = None,
        recent_history: object | None = None,  # unused in v1; M9 may use it
        rng: random.Random | None = None,
        audio_filter: str | None = None,
    ) -> str:
        """Return one primitive name for (intent, prosody).

        Rule table over INTENT_TO_PRIMITIVES, filtered by live registry.
        Optional ``audio_filter`` (``all`` / ``silent`` / ``sound``) or the
        operator's Settings → Animation audio pick-filter further narrows
        candidates so ambient randomisation can stay silent-only.
        M66: chosen by recency-WEIGHTED random draw (recently/frequently
        played candidates are deprioritised, never excluded) instead of the
        v1 uniform pick. Always returns a name that exists in the registry —
        even if it has to fall back to ULTIMATE_FALLBACK.
        """
        rng = rng or random
        all_names = set(self.all())

        def _audio_narrow(cands: list[str]) -> list[str]:
            """Apply Settings (or explicit) silent/sound pick filter."""
            try:
                from .animation_audio import filter_names
                narrowed = filter_names(cands, audio_filter)
            except Exception:
                log.debug("audio filter failed; keeping full candidate pool",
                          exc_info=True)
                return cands
            # Never empty a non-empty pool — fall back to unfiltered so a
            # strict silent filter still produces *some* motion.
            return narrowed if narrowed else cands

        # Try (intent, specific prosody) first, then (intent, None).
        candidate_keys = [(intent, prosody), (intent, None)] if prosody else [(intent, None)]

        for key in candidate_keys:
            candidates = [c for c in INTENT_TO_PRIMITIVES.get(key, []) if c in all_names]
            candidates = _audio_narrow(candidates)
            if candidates:
                # M66 — recency-weighted draw (was uniform rng.choice).
                pick = _recency_choice(candidates, rng)
                log.debug("pick_for_intent(%r, %r) -> %r from %s",
                          intent, prosody, pick, key)
                return pick

        # No rule-table match. Try a name literally equal to the intent.
        if intent in all_names:
            return intent

        # Final fallback.
        if ULTIMATE_FALLBACK in all_names:
            log.warning("pick_for_intent: no rule for (%r, %r); falling back to %r",
                        intent, prosody, ULTIMATE_FALLBACK)
            return ULTIMATE_FALLBACK
        pool = _audio_narrow(sorted(all_names)) or sorted(all_names)
        if pool:
            pick = rng.choice(pool)
            log.warning("pick_for_intent: no rule or fallback; random pick %r", pick)
            return pick
        raise RuntimeError("primitive registry is empty")

    # ---- discovery-tool helpers (the conscious-side tools call these) ----

    def list_dances_payload(self) -> list[dict]:
        return [
            {"name": p.name, "description": p.description}
            for p in sorted(self._load_dances().values(), key=lambda x: x.name)
        ]

    def list_emotions_payload(self) -> list[dict]:
        return [
            {"name": p.name, "description": p.description}
            for p in sorted(self._load_emotions().values(), key=lambda x: x.name)
        ]

    # ---- mood-driven selection (M27) ------------------------------------

    def by_category(self, category: str) -> list[Primitive]:
        """All primitives tagged with the given mood-category (from primitive_tags)."""
        from .primitive_tags import primitives_for, Category  # local import: optional
        names = primitives_for(category)  # type: ignore[arg-type]
        return [p for p in self.all().values() if p.name in names]

    def pick_for_mood(self, mood, top_n: int = 3, rng: random.Random | None = None) -> str | None:
        """Pick one primitive whose tags overlap the top categories for `mood`.

        M66: the draw is recency-weighted (see recency.py) so back-to-back
        mood picks rotate through the pool instead of looping one name.

        Returns None only when both: rule table is empty AND every fallback
        primitive happens to not be in the live registry.
        """
        from .primitive_tags import categories_for_mood, primitives_for_any
        rng = rng or random
        cats = categories_for_mood(mood, top_n=top_n)
        pool = [n for n in primitives_for_any(*cats) if n in self.all()]
        if not pool:
            return None
        # M66 — recency-weighted draw (was uniform rng.choice).
        return _recency_choice(pool, rng)


# Lazy module-level singleton so tests can substitute. The subconscious will
# construct + own its own instance for production.
_default: PrimitiveRegistry | None = None


def default_registry() -> PrimitiveRegistry:
    global _default
    if _default is None:
        _default = PrimitiveRegistry()
    return _default
