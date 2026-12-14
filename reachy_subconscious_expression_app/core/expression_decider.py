"""Offline expression decision model for issue #180.

Deterministic rule-based decider that picks at most one expression from
the existing library given a reply text chunk and emoji side-channel.

This is pure Python with no network access, no robot SDK import, and no
inference. It is fail-closed: unknown primitives become 'none'.
"""

from __future__ import annotations

import os
import random
import re
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Optional

from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from ..expression.primitives import PrimitiveRegistry




class Tier(str, Enum):
    NONE = "none"
    SUBTLE = "subtle"
    FULL = "full"


class ExpressionDecision(BaseModel):
    """Validated output of the decider."""
    model_config = ConfigDict(extra="forbid")

    tier: Tier
    primitive: Optional[str] = None
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    reason: str = ""

# Primitives allowed per tier
SUBTLE_PRIMITIVES = frozenset({
    "micro_head",
    "simple_nod", "uh_huh_tilt", "side_glance_flick",
    "attentive1", "attentive2", "thoughtful1", "thoughtful2",
    "understanding1", "understanding2",
})
FULL_PRIMITIVES = frozenset()  # All registry primitives (empty sentinel)


@dataclass
class DeciderConfig:
    """Runtime configuration (read from env in production, injected in tests)."""
    min_confidence: float = 0.6
    subtle_cooldown_s: float = 8.0
    full_cooldown_s: float = 90.0
    full_max_per_30min: int = 3
    night_time: str = ""  # HH:MM format
    quiet_hours_start: str = ""
    quiet_hours_end: str = ""

    @classmethod
    def from_env(cls) -> "DeciderConfig":
        return cls(
            min_confidence=float(os.getenv("REACHY_EXPR_MIN_CONFIDENCE", "0.6")),
            subtle_cooldown_s=float(os.getenv("REACHY_EXPR_SUBTLE_COOLDOWN_S", "8")),
            full_cooldown_s=float(os.getenv("REACHY_EXPR_FULL_COOLDOWN_S", "90")),
            full_max_per_30min=int(os.getenv("REACHY_EXPR_FULL_MAX_PER_30M", "3")),
            night_time=os.getenv("REACHY_EXPR_NIGHT_TIME", ""),
            quiet_hours_start=os.getenv("REACHY_EXPR_QUIET_START", ""),
            quiet_hours_end=os.getenv("REACHY_EXPR_QUIET_END", ""),
        )


# --- Emoji → category prior (simple lookup table, not semantic analysis) ---

EMOJI_TO_CATEGORY: dict[str, str] = {
    # Joy / happiness
    "😂": "cheerful", "😹": "cheerful", "🥳": "cheerful", "🎉": "cheerful",
    "😊": "calming", "😄": "cheerful", "🙂": "calming",
    # Sadness
    "😢": "sad", "😭": "sad", "😞": "displeased", "😔": "downcast",
    # Surprise / curiosity
    "😮": "surprised", "😯": "surprised", "🤔": "inquiring", "🤨": "incomprehensible2",
    # Interest / attention
    "👀": "attentive1", "🧐": "inquiring2", "✋": "helpful1",
    # Anger / frustration
    "😠": "furious", "😡": "furious", "😤": "frustrated",
    # Fear / anxiety
    "😨": "scared", "😱": "fear", "😰": "anxious",
    # Love / appreciation
    "❤️": "grateful", "💕": "loving", "🥰": "loving",
    # Disgust / stop
    "👎": "displeased1", "🚫": "go_away1",
    # Success / achievement
    "👍": "success",
    # Confusion
    "🫤": "indifferent1",
    # Neutral / acknowledgment
    "👏": "success2", "🙏": "grateful", "🤗": "comforting1",
}

# Emoji side channel takes precedence for category selection
EMOJI_PRIORITY = ["😂", "😢", "😮", "😠", "😨", "❤️", "👎", "👍", "👏", "🙏"]


def emoji_category(chunk_text: str, emoji_list: Optional[list[str]] = None) -> Optional[str]:
    """Return the first emoji category found, or None for no emoji match.

    The emoji side channel provides a weak prior for emotion category,
    used only when no stronger signal exists.
    """
    # If side channel provided, use it
    if emoji_list:
        for emoji in emoji_list:
            if emoji in EMOJI_TO_CATEGORY:
                return EMOJI_TO_CATEGORY[emoji]

    # Fallback: scan text for emoji characters (when no side channel or no match)
    for match in re.finditer(r"[\U0001F300-\U0001F9FF]", chunk_text):
        emoji = match.group()
        if emoji in EMOJI_TO_CATEGORY:
            return EMOJI_TO_CATEGORY[emoji]

    return None


def text_sentiment_heuristic(chunk_text: str) -> str:
    """Very light keyword-based sentiment guess.

    Returns a category string for lookup into TAGS.
    This is intentionally naive — the model (if available) handles nuance.
    """
    text = chunk_text.lower()

    # Happy / success
    if any(w in text for w in ["great", "awesome", "fantastic", "yay", "success", "win", "good"]):
        return "cheerful"

    # Sad / disappointed
    if any(w in text for w in ["sad", "disappointed", "bummer", "unfortunate", "sorry to hear"]):
        return "sad"

    # Curious / asking
    if any(w in text for w in ["what", "how", "why", "when", "where", "can i", "tell me"]):
        return "inquiring2"

    # Confused
    if any(w in text for w in ["huh", "what?", "confused", "wait", "actually"]):
        return "confused1"

    # Angry / frustrated
    if any(w in text for w in ["angry", "frustrated", "annoying", "stupid", "ridiculous"]):
        return "frustrated"

    # Surprise
    if any(w in text for w in ["wow", "really?", "no way", "surprise"]):
        return "surprised"

    # Default to calm / neutral
    return "calm"


def pick_primitive(
    category: str,
    registry: PrimitiveRegistry,
    tier: Tier,
    rng_seed: Optional[int] = None,
) -> Optional[str]:
    """Pick a primitive from the registry for the given category and tier.

    Uses registry.pick_for_intent(category) and filters by tier constraints.

    Returns None if no valid primitive can be chosen.
    """
    rng = random.Random(rng_seed)

    # Get candidate from registry's pick_for_intent (returns single name)
    try:
        candidate = registry.pick_for_intent(category, prosody=None, rng=rng)
    except RuntimeError:
        # Registry empty
        return None

    if not candidate:
        return None

    # Validate tier constraints
    if tier == Tier.NONE:
        return None
    elif tier == Tier.SUBTLE:
        # Only allow subtle primitives
        if candidate in SUBTLE_PRIMITIVES:
            return candidate
        # Fall back to subtle primitive if available
        for subtle in SUBTLE_PRIMITIVES:
            if registry.validate_name("emotion", subtle) or registry.validate_name("dance", subtle):
                return subtle
        return None
    elif tier == Tier.FULL:
        # All registry primitives allowed
        return candidate

    return None


def decide(
    chunk_text: str,
    emoji_list: Optional[list[str]] = None,
    *,
    registry: Optional[PrimitiveRegistry] = None,
    config: Optional[DeciderConfig] = None,
    rng_seed: Optional[int] = None,
    allow_full: bool = True,
    in_sleep: bool = False,
    in_quiet_hours: bool = False,
) -> ExpressionDecision:
    """Main decision point: given a chunk, return a validated ExpressionDecision.

    This is deterministic: given the same inputs, it returns the same output.
    It does NOT access network, disk (beyond registry load), or robot SDK.

    Parameters
    ----------
    chunk_text: str
        The reply text after markdown/emoji strip, ready for TTS.
    emoji_list: Optional[list[str]]
        Emoji side-channel extracted from the original chunk.
    registry: Optional[PrimitiveRegistry]
        Inject for testing; uses default_registry() in production.
    config: Optional[DeciderConfig]
        Inject for testing; uses default from_env() in production.
    rng_seed: Optional[int]
        Inject for deterministic test reproducibility.
    allow_full: bool
        If False, only none/subtle tiers are produced.
    in_sleep, in_quiet_hours: bool
        Safety gates: when True, only 'none' is allowed.
    """
    if in_sleep or in_quiet_hours:
        return ExpressionDecision(tier=Tier.NONE, reason="safety gate active")

    if not chunk_text.strip():
        return ExpressionDecision(tier=Tier.NONE, reason="empty chunk")

    if registry is None:
        from ..expression.primitive_tags import TAGS as _TAGS  # noqa: F401 - triggers load
        from ..expression.primitives import default_registry

        registry = default_registry()
    config = config or DeciderConfig.from_env()

    # Determine category from emoji (priority) or text sentiment
    cat = emoji_category(chunk_text, emoji_list)
    if cat is None:
        cat = text_sentiment_heuristic(chunk_text)

    # Determine allowed tier - restraint by default (subtle/none), full only when explicitly allowed
    if not allow_full:
        tier = Tier.SUBTLE
    else:
        # Default to subtle; full only for explicit high-confidence cases
        tier = Tier.SUBTLE

    # Pick primitive
    primitive = pick_primitive(cat, registry, tier, rng_seed=rng_seed)
    # Validate against registry (fail-closed)
    if primitive is not None:
        valid = registry.validate_name(kind="emotion", name=primitive) or False
        if not valid:
            # try dance
            valid = registry.validate_name(kind="dance", name=primitive) or False
        if not valid:
            primitive = None

    if primitive is None:
        tier = Tier.NONE
        reason = "no primitive"
    elif tier == Tier.FULL:
        reason = f"full tier for {cat}"
    else:
        reason = f"subtle tier for {cat}"
    confidence = 0.7 if primitive else 0.0

    return ExpressionDecision(
        tier=tier,
        primitive=primitive,
        confidence=confidence,
        reason=reason,
    )