"""3-voice narrator broadcast format.

Each tick produces three sequential desires (queued, played by subconscious):

  1. NEWS    voice — "Three recent milestones: <a>, <b>, <c>. Next up: <d>."
  2. DEV     voice — walks the current ⬜/🔨 milestone in progressively more detail
                     across successive ticks (depth_idx persists in state).
  3. PHIL    voice — short philosophical aphorism matching the current mood.

Voice rotation: each role draws from its own pool so the broadcasts feel
like distinct narrators.

Mood for broadcasts: inferred from STATUS.md (deliberately not the live M27
singleton — narrator is offline/dev storytelling, not robot affect).
  - any 🚧 BLOCKED → "reflective"
  - any 🔥 priority pending → "energized"
  - otherwise → "focused"
"""

from __future__ import annotations

import random
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from .scripts import MILESTONE_SCRIPTS, script_for


HOME = Path.home()
STATUS_MD = HOME / "reachy-subconscious-expression-app" / "STATUS.md"


# ---- voice pools per role ------------------------------------------------

NEWS_VOICES = ["en_US-ryan-medium", "en_US-ryan-low", "en_US-lessac-medium"]
DEV_VOICES  = ["en_US-amy-medium", "en_US-amy-low", "en_GB-jenny_dioco-medium"]
PHIL_VOICES = ["en_GB-alan-low", "en_US-lessac-low", "en_US-amy-low"]


def pick_voice(role: str, exclude: str | None = None) -> str:
    pool = {"news": NEWS_VOICES, "dev": DEV_VOICES, "phil": PHIL_VOICES}.get(role, NEWS_VOICES)
    options = [v for v in pool if v != exclude] or pool
    return random.choice(options)


# ---- mood ----------------------------------------------------------------

MOODS = {
    "focused":     "calm and steady, the work is going well",
    "energized":   "excited; a priority milestone is in flight",
    "reflective":  "thoughtful; something is blocked and needs attention",
    "proud":       "satisfied; a milestone just landed",
}

APHORISMS_BY_MOOD = {
    "focused": [
        "The work proceeds, and the work proceeds.",
        "What matters is the next clean step, not the final shape.",
        "Patience is a kind of action.",
        "We are what we repeatedly do.",
    ],
    "energized": [
        "Strike while the iron is warm; the fire is yours.",
        "Velocity is honest, but direction is everything.",
        "When the wind rises, raise the sail.",
    ],
    "reflective": [
        "What blocks the path becomes the path.",
        "The wise carpenter does not blame the wood.",
        "Sit with the obstacle; it has something to teach.",
        "He who has a why to live can bear almost any how.",
    ],
    "proud": [
        "Done is the engine of the next thing.",
        "Celebrate small completions; they make the larger ones possible.",
        "What we know is a drop. What we have built is also a drop, and a drop is enough today.",
    ],
}


# ---- milestone parser ----------------------------------------------------

@dataclass
class MilestoneRow:
    id: str
    status: str
    title: str
    one_line: str


def parse_status() -> list[MilestoneRow]:
    if not STATUS_MD.exists():
        return []
    rows: list[MilestoneRow] = []
    for line in STATUS_MD.read_text().splitlines():
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = [re.sub(r"\*\*", "", c).strip() for c in line.strip("|").split("|")]
        if len(cells) < 4:
            continue
        if not re.match(r"^M\d+(\.\d+)?$", cells[0]):
            continue
        if cells[1] not in ("✅", "🔨", "⬜", "🚧", "🔥"):
            continue
        rows.append(MilestoneRow(cells[0], cells[1], cells[2], cells[3]))
    return rows


def mood_from_status(rows: Iterable[MilestoneRow]) -> str:
    rows = list(rows)
    if any(r.status == "🚧" for r in rows):
        return "reflective"
    if any(r.status == "🔥" for r in rows):
        return "energized"
    # If the most recent ✅ is the very last row in the file, we just landed it
    last_done = None
    last_idx = -1
    for i, r in enumerate(rows):
        if r.status == "✅":
            last_done = r
            last_idx = i
    if last_done and last_idx >= len(rows) - 3:
        return "proud"
    return "focused"


def title_for_news(m: MilestoneRow) -> str:
    """Compact human-readable title for the news beat."""
    # Strip leading "Priority:" etc and trailing trailing parentheticals
    title = re.sub(r"^\W*Priority:\s*", "", m.title)
    title = re.sub(r"\s*\(.*?\)\s*$", "", title)
    return title.strip()


def _spell_id(mid: str) -> str:
    """'M22.6' -> 'M twenty two point six' for piper to read smoothly."""
    parts = mid[1:].split(".")
    major_num = int(parts[0])
    def _spell_num(n: int) -> str:
        WORDS = {0:"zero",1:"one",2:"two",3:"three",4:"four",5:"five",6:"six",7:"seven",8:"eight",9:"nine",
                 10:"ten",11:"eleven",12:"twelve",13:"thirteen",14:"fourteen",15:"fifteen",16:"sixteen",
                 17:"seventeen",18:"eighteen",19:"nineteen",20:"twenty",30:"thirty"}
        if n in WORDS:
            return WORDS[n]
        if 20 <= n < 30:
            return "twenty " + WORDS[n - 20]
        return str(n)
    out = "M " + _spell_num(major_num)
    if len(parts) > 1:
        minor = int(parts[1])
        out += " point " + _spell_num(minor)
    return out


# ---- beat builders -------------------------------------------------------

def build_news_beat(rows: list[MilestoneRow]) -> str:
    done = [r for r in rows if r.status == "✅"]
    upcoming = [r for r in rows if r.status in ("🔨", "🔥")]
    if not upcoming:
        upcoming = [r for r in rows if r.status == "⬜"]
    if not done and not upcoming:
        return "No milestone news today. The build is quiet."

    # 3 most recent done (last 3 in file order — STATUS.md is roughly chronological)
    recent = done[-3:] if len(done) >= 3 else done
    parts = []
    if recent:
        names = [f"{_spell_id(r.id)}: {title_for_news(r)}" for r in recent]
        parts.append("Three recent milestones. " + ". ".join(names) + ".")
    if upcoming:
        nxt = upcoming[0]
        parts.append(f"Next up, {_spell_id(nxt.id)}: {title_for_news(nxt)}.")
    return " ".join(parts)


def build_dev_beat(state: dict, rows: list[MilestoneRow]) -> tuple[str, str, int]:
    """Walk the current focus in progressively more detail. Returns (text, milestone_id, new_depth)."""
    # Choose the in-progress milestone if any, else the most recent ✅
    in_progress = [r for r in rows if r.status in ("🔨", "🔥")]
    target = in_progress[0] if in_progress else next(
        (r for r in reversed(rows) if r.status == "✅"), None,
    )
    if target is None:
        return ("No active milestone to detail.", "M1", 0)

    last_target = state.get("dev_milestone_id")
    depth = int(state.get("dev_depth_idx", 0)) if last_target == target.id else 0

    script = script_for(target.id)
    if depth >= len(script):
        depth = 0  # loop within the same milestone
    return (script[depth], target.id, depth + 1)


def build_phil_beat(mood: str) -> str:
    lines = APHORISMS_BY_MOOD.get(mood) or APHORISMS_BY_MOOD["focused"]
    return random.choice(lines)
