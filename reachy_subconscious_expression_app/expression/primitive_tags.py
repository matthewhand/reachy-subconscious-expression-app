"""Mood categories for 101 tagged primitives (20 dances and 81 emotions).

The reference catalog includes 20 dances and 85 emotions. Four deliberately
untagged utility moves remain available for explicit requests: waiting, mini-deep-sleep, toc-toc-toc, and wake-mini-up.
The mood selector uses the tagged pool. Each tagged primitive gets categories from CATEGORIES. The mood model
(M27) computes a category-score vector from (valence, arousal, engagement),
then picks the top-N categories and unions their primitive pools.

When new emotions arrive from the HF dataset, add them to TAGS below — no
code change required elsewhere.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


# The 12 mood-aligned categories used for primitive routing.
Category = Literal[
    "calm", "curious", "joy", "excited", "playful", "proud",
    "love", "sad", "angry", "fearful", "bored", "shy",
]

CATEGORIES: tuple[Category, ...] = (
    "calm", "curious", "joy", "excited", "playful", "proud",
    "love", "sad", "angry", "fearful", "bored", "shy",
)


@dataclass(frozen=True)
class MoodAxes:
    valence: float = 0.0     # -1 (sad/angry) → +1 (joyful)
    arousal: float = 0.0     # -1 (tired/calm) → +1 (excited/agitated)
    engagement: float = 0.6  # 0 (withdrawn) → 1 (engaged)


# Tag dictionary. Each primitive → list of categories it fits.
# (Curated 2026-05-16. Source-of-truth lives here; M24 QA can audit.)
TAGS: dict[str, list[Category]] = {
    # --- DANCES (20) ---
    "simple_nod":              ["calm", "love"],
    "yeah_nod":                ["joy", "proud"],
    "uh_huh_tilt":              ["calm", "joy"],
    "side_to_side_sway":       ["calm", "love"],
    "pendulum_swing":          ["calm", "sad"],
    "headbanger_combo":        ["excited", "joy"],
    "groovy_sway_and_roll":    ["excited", "playful"],
    "polyrhythm_combo":        ["excited", "playful"],
    "head_tilt_roll":          ["curious", "playful"],
    "sharp_side_tilt":         ["curious", "angry"],
    "side_glance_flick":       ["curious", "shy"],
    "chin_lead":               ["proud", "joy"],
    "neck_recoil":             ["fearful", "angry"],
    "dizzy_spin":              ["playful", "fearful"],
    "interwoven_spirals":      ["playful"],
    "side_peekaboo":           ["playful", "shy"],
    "chicken_peck":            ["playful"],
    "jackson_square":          ["playful"],
    "grid_snap":               ["playful"],
    "stumble_and_recover":     ["playful"],

    # --- EMOTIONS (81) ---
    # joy / love / proud / playful
    "amazed1":                 ["excited", "curious"],
    "anxiety1":                ["fearful", "shy"],
    "attentive1":              ["calm", "curious"],
    "attentive2":              ["calm", "curious"],
    "boredom1":                ["bored"],
    "boredom2":                ["bored", "playful"],
    "calming1":                ["calm", "love"],
    "cheerful1":               ["joy"],
    "come1":                   ["love", "playful"],
    "confused1":               ["shy", "curious"],
    "contempt1":               ["angry"],
    "curious1":                ["curious"],
    "dance1":                  ["excited", "joy"],
    "dance2":                  ["excited", "playful"],
    "dance3":                  ["excited", "playful"],
    "disgusted1":              ["angry"],
    "displeased1":             ["angry"],
    "displeased2":             ["angry"],
    "downcast1":               ["sad"],
    "dying1":                  ["sad"],
    "electric1":               ["excited"],
    "enthusiastic1":           ["excited", "joy"],
    "enthusiastic2":           ["joy", "excited"],
    "exhausted1":              ["bored", "sad"],
    "fear1":                   ["fearful"],
    "frustrated1":             ["angry", "bored"],
    "furious1":                ["angry"],
    "go_away1":                ["angry"],
    "grateful1":               ["love", "proud"],
    "helpful1":                ["joy", "love"],
    "helpful2":                ["love", "calm"],
    "impatient1":              ["angry", "bored"],
    "impatient2":              ["angry"],
    "incomprehensible2":       ["shy"],
    "indifferent1":            ["calm", "bored"],
    "inquiring1":              ["curious"],
    "inquiring2":              ["curious"],
    "inquiring3":              ["curious"],
    "irritated1":              ["angry"],
    "irritated2":              ["angry"],
    "laughing1":               ["joy", "playful"],
    "laughing2":               ["joy", "playful"],
    "lonely1":                 ["sad"],
    "lost1":                   ["shy", "sad"],
    "loving1":                 ["love"],
    "no1":                     ["angry"],
    "no_excited1":             ["angry", "excited"],
    "no_sad1":                 ["sad"],
    "oops1":                   ["shy", "playful"],
    "oops2":                   ["shy", "playful"],
    "proud1":                  ["proud"],
    "proud2":                  ["proud"],
    "proud3":                  ["proud", "playful"],
    "rage1":                   ["angry"],
    "relief1":                 ["calm", "joy"],
    "relief2":                 ["calm"],
    "reprimand1":              ["angry"],
    "reprimand2":              ["angry"],
    "reprimand3":              ["angry", "playful"],
    "resigned1":               ["sad", "bored"],
    "sad1":                    ["sad"],
    "sad2":                    ["sad"],
    "scared1":                 ["fearful"],
    "serenity1":               ["calm"],
    "shy1":                    ["shy"],
    "sleep1":                  ["bored", "calm"],
    "success1":                ["proud", "joy"],
    "success2":                ["proud", "playful"],
    "surprised1":              ["excited", "curious"],
    "surprised2":              ["excited", "curious"],
    "thoughtful1":             ["curious", "calm"],
    "thoughtful2":             ["curious", "calm"],
    "tired1":                  ["bored"],
    "uncertain1":              ["shy"],
    "uncomfortable1":          ["shy"],
    "understanding1":          ["calm", "love"],
    "understanding2":          ["calm", "love"],
    "welcoming1":              ["love", "joy"],
    "welcoming2":              ["love", "joy"],
    "yes1":                    ["joy", "calm"],
    "yes_sad1":                ["sad"],
}


def categories_for(name: str) -> list[Category]:
    """Return categories for a primitive name; [] if unknown."""
    return TAGS.get(name, [])


def primitives_for(category: Category) -> list[str]:
    """Return all primitive names tagged with the given category."""
    return [name for name, cats in TAGS.items() if category in cats]


def primitives_for_any(*categories: Category) -> list[str]:
    """Union of primitives tagged with any of the given categories."""
    seen: set[str] = set()
    out: list[str] = []
    for c in categories:
        for n in primitives_for(c):
            if n not in seen:
                seen.add(n)
                out.append(n)
    return out


# ---- mood vector → categories --------------------------------------------

def categories_for_mood(mood: MoodAxes, top_n: int = 3) -> list[Category]:
    """Map a (valence, arousal, engagement) mood to the top-N matching categories.

    Heuristic. Tuned to feel right rather than be psychometrically perfect.
    """
    v, a, e = mood.valence, mood.arousal, mood.engagement

    # Scores per category. Higher = more applicable.
    scores: dict[Category, float] = {
        "calm":    (1 - abs(v)) * (1 - max(a, 0)) * (1 - 0.5*abs(e - 0.5)),
        "curious": max(e - 0.4, 0) * (1 - abs(a) * 0.5),
        "joy":     max(v, 0) * max(a, 0) * e,
        "excited": max(v, 0) * max(a - 0.3, 0),
        "playful": max(v, 0) * max(a, 0) * max(e - 0.3, 0) * 0.9,
        "proud":   max(v, 0) * (1 - abs(a - 0.2)) * 0.7,
        "love":    max(v, 0) * max(0.3 - a, 0) + 0.2 * e,
        "sad":     max(-v, 0) * max(-a, 0),
        "angry":   max(-v, 0) * max(a, 0),
        "fearful": max(-v, 0) * max(a, 0) * (1 - e),
        "bored":   max(-a, 0) * (1 - e),
        "shy":     (1 - e) * (1 - abs(v) * 0.5),
    }
    ranked = sorted(scores.items(), key=lambda kv: -kv[1])
    return [c for c, s in ranked[:top_n] if s > 0.05] or ["calm"]


def pool_for_mood(mood: MoodAxes, top_n: int = 3) -> list[str]:
    """Convenience: directly get the primitive pool for a given mood."""
    return primitives_for_any(*categories_for_mood(mood, top_n))
