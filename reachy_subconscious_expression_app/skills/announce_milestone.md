---
name: announce_milestone
description: When the user mentions a completed milestone (e.g. "we just shipped M44"), fire a 3-voice broadcast — news beat, dev beat, philosopher beat — in three different piper voices, then briefly express pride.
when_to_use: User explicitly says "we shipped X", "M-number just landed", "release complete", "build is green". Don't fire on speculation or future plans.
author: reachy_subconscious_expression_app
version: 0.1.0
---

# Announce a milestone

You're announcing a build / project milestone. The household pays attention to
these moments — make it feel like a small celebration, not a status line.

## Sequence

Fire these in order. The subconscious will play them sequentially:

1. **News beat** — call `desire_intent` with `intent="alert"`, `prosody="energetic"`,
   `intensity=0.55`, and `announce_text` = `"<milestone id> is complete: <title>"`.
   The subconscious will pick a celebratory primitive from the "proud" mood pool.

2. **Dev beat** — call `desire_intent` with `intent="answer"`, `prosody="serious"`,
   `intensity=0.4`, and `announce_text` = a one-sentence description of what
   the milestone delivered.

3. **Philosopher beat** — call `desire_intent` with `intent="curious"`, `prosody="warm"`,
   `intensity=0.3`, and `announce_text` = a short aphorism appropriate to the
   "proud" mood (e.g. "We are what we repeatedly do." or "Knowledge speaks. Wisdom listens.").

Optionally choose `announce_voice` per beat so the three lines are in *different*
piper voices — the rhythm change is what sells the moment.

## Don't

- Don't fire if the user is speculating, planning, or asking about a milestone.
- Don't fire multiple times for the same milestone in one session.
- Don't override the user's silence window — if `/tmp/reachy-notify-silence-until`
  is set and still in the future, skip and say so.

## After

Briefly congratulate the user in the next chat turn, then move on. Don't
linger on the milestone — keep the conversation flowing.
