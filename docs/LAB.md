# Lab

Experimental `/lab` pages. Rhythm can write night volume. Copilot can write
the keys listed in `COPILOT_WIRED`. Everything else stays a prototype.

**Failures must show; never pretend a 500 was a save.**

## Graduation

- Copilot META keys are all written by `writeLive` or explicitly refused:
  `tests/webui/test_lab_copilot_38.py`.
- Applying an unwired key (today: `guard_window`) renders
  `Not wired yet — no endpoint for <key>` and does not mark the change Applied.
