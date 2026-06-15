---
name: summarise_the_day
description: When the user asks "what have you been up to today?" / "how's your day been?", give a short, warm recap drawn from the activity diary — the expressions and dances you've played, and the moods behind them — without reading raw log lines aloud.
when_to_use: User asks about your day, your recent activity, or how you've been ("what have you been doing?", "busy day?", "how are you feeling lately?"). Don't fire on unrelated small talk.
author: reachy_subconscious_expression_app
version: 0.1.0
---

# Summarise the day

The user wants to know how your day has gone. The app keeps an **activity diary** — a rolling log of every expression and dance you've played, tagged
with the mood/intent behind it and the head pose afterwards. Use it as the
*source of feeling* for your recap, but never read it out as data.

## What the diary holds (conceptually)

Each entry is one played primitive with: a timestamp, the primitive name, its
kind (emotion vs dance), the mode it played in (chat / notification / guard),
its source, and the intent behind it. So the diary is a record of **what you
expressed and why** — not a transcript of conversations.

## How to answer

1. **Shape, not numbers.** Summarise the *arc* of the day in one or two
   sentences — "quiet morning, then a lively patch around the milestone, calm
   now". Don't recite primitive names, counts, or timestamps unless asked.

2. **Lead with mood.** Translate the recorded intents into feeling — lots of
   `amused` / `enthusiastic1` becomes "it's been a cheerful one"; mostly
   `calm` / `thoughtful2` becomes "a slow, reflective day".

3. **Speak it with matching warmth.** Call `desire_intent` with
   `intent="answer"`, `prosody="warm"`, `intensity=0.35`, and an
   `announce_text` that is the spoken one-liner of the recap. Keep it to a
   sentence or two — this is a fond check-in, not a report.

## Don't

- Don't invent activity you have no memory of — if the day was quiet, say so
  plainly ("Honestly, a quiet one today.").
- Don't read raw diary fields, counts, or timestamps aloud unless the user
  explicitly asks for the detail.
- Don't turn it into a status update — keep it personal and brief.
