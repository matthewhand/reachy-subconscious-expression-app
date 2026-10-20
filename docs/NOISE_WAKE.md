# Noise-to-Statue (issue #63)

A sustained sound above the room's ambient level moves an **unlocked** SLEEPING
Reachy to **Statue**: rested (motors off), wave detector and wake word armed.

It never energises the motors, never starts a chat, never plays audio and
never restores the volume. Only a wake word or a wave stands Reachy up into
chat. It is ignored while sleep-locked, e-stopped or in guard mode.

The same Sleep → Statue rest path can be requested without waiting for room
noise (issue #89): guardian verb `statue_rest` (also `wake:statue_rest` /
`wake:motors_off`) or `POST /statue_rest`. That request is refused with a
clear reason under sleep lock or e-stop. Existing `wake:statue` still
energises the motors.

How it works: the always-on wake-word listener already reads the mic; each
~30 ms block's RMS is handed to `guardian/noise_wake.py` (nothing is recorded or
stored). The ambient baseline comes from `/tmp/reachy-ambient-noise.json`
(max of the 5-min and 30-min averages); a missing, stale or chat-suppressed
file falls back to a fixed baseline.

A sound counts when RMS stays above `max(FLOOR, RATIO x ambient)` for `MIN_S`
seconds (dips shorter than `GAP_S` are tolerated, speech has pauses). After a
trigger there is a `COOLDOWN_S` pause, and the first `GRACE_S` after falling
asleep is ignored (the goodbye and its echo).

| Env | Default | Meaning |
|---|---|---|
| `REACHY_NOISE_WAKE` | `on` | master switch (user setting `noise_wake_enabled` overrides) |
| `REACHY_NOISE_WAKE_MIN_S` | 2.0 | sustained seconds |
| `REACHY_NOISE_WAKE_RATIO` | 3.0 | x ambient (sensitivity low=5, normal=3, high=2 overrides) |
| `REACHY_NOISE_WAKE_FLOOR` | 0.02 | absolute RMS floor |
| `REACHY_NOISE_WAKE_COOLDOWN_S` | 60 | gap between triggers |
| `REACHY_NOISE_WAKE_GAP_S` | 0.6 | tolerated dip |
| `REACHY_NOISE_WAKE_GRACE_S` | 20 | ignore noise after falling asleep |
| `REACHY_NOISE_WAKE_STALE_S` | 30 | ambient file older than this is unknown |

By voice: "turn noise wake on / off", "make noise wake more / less sensitive".
After the idle timeout Reachy returns to Sleep and a new noise event can bring
it back to Statue again.
