# Lab

Experimental `/lab` pages. Deck can request modes and other confirmed
robot controls. Mood Pad can queue a selected primitive. Rhythm can
write night volume. Copilot can write the keys listed in `COPILOT_WIRED`.

**Failures must show; never pretend a 500 was a save.**

## Graduation checklist

Rhythm's production editor is `/schedule`, available from the calendar.

- Copilot META keys are all written by `writeLive` or explicitly refused:
  `tests/webui/test_lab_copilot_38.py`.
- Applying an unwired key (today: `guard_window`) renders
  `Not wired yet — no endpoint for <key>` and does not mark the change Applied.

## What does *not* graduate

- Lab HUD chrome (fake Ann/Voice/SFX ticks, Sleep/Active lifecycle that
  ignores Statue/Animated).
- Heuristic / simulated matchers (Copilot's local intent parser) until they
  call a real LLM or the settings registry.
- Anything that writes motors or config without an Apply confirmation.

## How to pick the next graduate

Use it for a week on the robot. The winner is the page you open instead of
the form it would replace.

- Prefer **Deck** if Glance's camera-first stage is too cinematic and you
  want a tile console.
- Prefer **Mood Pad** if Puppet's emotion grid is too much of a list.
- Prefer **Copilot** if Settings forms are the thing you avoid.

When you pick one, follow the checklist above. Update `EXPERIMENTS` in
`webui/lab_catalog.py` and the Lab index cards in the same PR.
