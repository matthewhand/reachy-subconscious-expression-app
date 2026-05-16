"""Narrator — periodic milestone heartbeat narrations.

Every 2 minutes (configurable via NARRATOR_INTERVAL_S) the narrator picks
the most recent ✅ milestone and enqueues one short sentence about it via
the subconscious queue. Each subsequent fire goes deeper on the same
milestone until its script is exhausted, then loops back to M1.

When a *new* most-recent milestone appears (the user's work advances), the
narrator switches to it at depth 0 on the next fire.

Voices rotate through the piper voice list so each line has variety.

State at /tmp/reachy-narrator-state.json. Stop the narrator by stopping
the systemd unit or the foreground process.
"""
