# Barge-in and STT gating (local pipeline) — issue #61

Before #61, every utterance the voice detector closed (200 ms or more) cancelled
Reachy's current reply before speech-to-text had even run. A TV or room
conversation therefore cut off every reply, and fed long background clips to the
on-board STT, which flooded the Pi's CPU.

## What happens now

For each closed utterance, `LocalPipelineHandler` measures:

- the duration;
- the speech-frame RMS (normalised 0..1, the same scale as the ambient-noise
  publisher);
- whether Reachy's reply audio was playing.

It then asks `conversation/barge_policy.py` what to do.

| Reachy is… | Result |
|---|---|
| idle | Too quiet (below ambient + `REACHY_STT_MARGIN_DB`, never below `REACHY_STT_MIN_RMS`): **not transcribed**. A 30 s capped clip that isn't strict-loud: **not transcribed**. Anything else starts a normal turn. |
| busy (reply generating or playing) | Shorter than `REACHY_BARGE_MIN_MS`, quieter than ambient + `REACHY_BARGE_MARGIN_DB` (plus `REACHY_BARGE_TTS_EXTRA_DB` while Reachy is speaking), or inside the debounce window: **ignored, the reply continues, no STT**. Otherwise it becomes a *candidate*: it is transcribed **without** cancelling the reply, and interrupts only if the transcript has at least `REACHY_BARGE_MIN_WORDS` words (and the debounce window is still clear). |
| busy, but the previous utterance is a *short fragment* (under `REACHY_BARGE_MERGE_MAX_FIRST_S`) with no transcript yet and this one started within `REACHY_BARGE_MERGE_S` of it | **Merged**: both clips are joined and STT restarts on the whole sentence. A complete-enough first clip is left running so a follow-up does not cancel a slow STT. |

Ambient comes from `/tmp/reachy-ambient-noise.json`: the 5-min mean, then the
30-min mean, then `rms_now`. A file that is missing, unreadable, or older than
`REACHY_BARGE_AMBIENT_STALE_S` uses `REACHY_BARGE_FALLBACK_AMBIENT` instead.

Every decision is logged at INFO with the level, the threshold and the ambient
source, for tuning. Example:

    utterance 1.52s not transcribed — skip (quiet-while-speaking; level=0.0610 thr=0.0796 ambient=0.0200/fallback)

The pipeline also reports barge activity to `core/barge_signal.py`:

- the expression model **skips** its calls during an interruption storm;
- it **discards** a result when the turn was cancelled while its call was in
  flight.

## Knobs (env, read when the conversation handler is created)

| Variable | Default | Meaning |
|---|---|---|
| `REACHY_BARGE_ENABLED` | `1` | `0` = legacy: every utterance interrupts immediately |
| `REACHY_BARGE_MIN_MS` | `1000` | minimum utterance length (ms) that may interrupt |
| `REACHY_BARGE_MIN_WORDS` | `2` | minimum transcript words to interrupt |
| `REACHY_BARGE_MARGIN_DB` | `8` | interrupt only if speech is this many dB above ambient |
| `REACHY_BARGE_TTS_EXTRA_DB` | `6` | extra dB required while Reachy's audio is playing (also used for 30 s capped clips) |
| `REACHY_BARGE_DEBOUNCE_S` | `2.0` | at most one accepted interruption per window |
| `REACHY_BARGE_MERGE_S` | `1.5` | merge into the previous utterance if it starts within this gap, that one has no transcript yet, and it was shorter than `REACHY_BARGE_MERGE_MAX_FIRST_S` |
| `REACHY_BARGE_MERGE_MAX_FIRST_S` | `0.9` | only merge if the previous utterance was shorter than this (complete sentences keep their STT) |
| `REACHY_STT_MARGIN_DB` | `0` | any utterance: skip STT below ambient + this margin |
| `REACHY_STT_MIN_RMS` | `0.01` | absolute floor: skip STT below this level |
| `REACHY_BARGE_FALLBACK_AMBIENT` | `0.02` | ambient RMS used when the ambient file is unusable |
| `REACHY_BARGE_AMBIENT_STALE_S` | `600` | ambient file older than this counts as stale |
| `REACHY_STT_CAP_STRICT` | `1` | a 30 s capped utterance needs the strict threshold to be transcribed |
| `REACHY_EXPRESS_STORM_COUNT` | `3` | barge events within the window that pause the expression model |
| `REACHY_EXPRESS_STORM_WINDOW_S` | `20` | storm window (s) |
| `EXPRESS_LLM_MAX_RETRIES` | `1` | expression call transport retries, clamped 0..1 (instructor makes one attempt) |
| `EXPRESS_WORD_THRESHOLD` | `100` | one ambient expression per this many new transcript words |

## Tuning

- **Reachy ignores you when you interrupt:** lower `REACHY_BARGE_MARGIN_DB` or
  `REACHY_BARGE_TTS_EXTRA_DB` (for example to 3), or `REACHY_BARGE_MIN_WORDS=1`.
- **TV still interrupts:** raise `REACHY_BARGE_MARGIN_DB` or
  `REACHY_BARGE_MIN_WORDS`.
- **Reachy ignores quiet speech when idle:** lower `REACHY_STT_MIN_RMS`.
- **A follow-up clip cancels a complete sentence before the reply starts:**
  that is merge-cancel. Raise `REACHY_BARGE_MERGE_MAX_FIRST_S` only if you
  still want longer first clips joined; the default leaves anything ≥ 0.9 s
  running.

The INFO log lines show the measured levels to calibrate against.

Trade-off: an accepted interruption takes effect once STT has returned
(typically 1–6 s on the Pi), not the instant you start talking.
