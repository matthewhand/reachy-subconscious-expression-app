# Build status — reachy_subconscious_expression_app

Last updated: 2026-05-16 (autonomous run starting after M1.5).

## Canonical milestone tracker

| # | Status | Milestone | One-line |
|---|---|---|---|
| M1 | ✅ | Study | Survey refs/ + installed apps. |
| **M1.5** | ✅ | **Motor smoke test (de-risk)** | All 3 phases passed on real hardware 2026-05-16 03:56. |
| M2 | 🔨 | WebUI on stock conv app | FastAPI + HTMX + Alpine, 6 tabs, port 8082. |
| M3 | ⬜ | Motion-desire schema + Pydantic | |
| M4 | ⬜ | Primitive registry + discovery tools | |
| M5 | ⬜ | External-profile with desire-emitting tools | |
| M6 | ⬜ | Subconscious service v1 | |
| M7 | ⬜ | Wake-word integration | pymicro default. |
| M8 | ⬜ | Guardian thread + sleep/wake lifecycle | |
| M9 | ⬜ | Expression LLM | HF deployed backend. |
| M10 | ⬜ | MCP stdio proof-of-concept | |
| M11 | ⬜ | Polish + boot integration | |
| M12 | ⬜ | Optional: start-asleep flag | |
| M13 | ⬜ | Home Assistant via MCP | |
| M14 | ⬜ | Skills/commands system *(P3)* | |
| M15 | ⬜ | Sandbox for skill execution *(P3)* | |
| M16 | ⬜ | WebUI: API tokens & credentials *(P3)* | |
| M17 | ⬜ | Cold-start primitive preload toggle | |
| M18 | ⬜ | Head-tracking subsystem | |
| M19 | ⬜ | Person-detect-on-wake "Human" greeting | |

Legend: ✅ done · 🔨 in progress · ⬜ todo · 🚧 BLOCKED.

## M1.5 — Motor smoke test ✅

Script: `tests/smoke/motor_smoke.py`. Run with `/venvs/apps_venv/bin/python tests/smoke/motor_smoke.py --phase {a|b|c}`.

| Phase | What | Result |
|---|---|---|
| a | enable + emotion(`welcoming1`) + sleep | ✅ ~14 s; visible head motion + sound effect |
| b | a + dance(`simple_nod`) | ✅ ~20 s; visible nodding |
| c | b + espeak TTS "Hello, I am alive." to `plug:reachymini_audio_sink` | ✅ ~21 s; speech audible |

### Facts established (use these in later milestones)

- **Daemon must be running.** `ReachyMini()` connects via `ws://localhost:8000/ws/sdk`; daemon binds 0.0.0.0:8000 (also 8443 for WebRTC signalling). Without daemon, `ConnectionError: ... daemon is running and accessible`.
- **SDK API on the `ReachyMini` object** (verified working):
  - `enable_motors()` / `disable_motors()`
  - `wake_up()` / `goto_sleep()` — gestural transitions
  - `play_move(move)` — sync; `async_play_move(move)` — async
  - `cancel_move()`
  - `goto_target(head=..., antennas=..., duration=...)`
  - `set_target_head_pose(pose)` / `set_target_antenna_joint_positions([l,r])`
- **Emotion playback**: `RecordedMoves("pollen-robotics/reachy-mini-emotions-library").get(name)` → `reachy.play_move(...)`. Sound effects play through `reachymini_audio_sink` automatically.
- **Dance playback**: `DanceQueueMove(name)` from `reachy_mini_conversation_app.dance_emotion_moves`, then `reachy.play_move(...)`. The wrapper makes a dance into a `Move` so it goes through the same API as emotions.
- **TTS path**: `espeak -w out.wav <text>` then `aplay -D plug:reachymini_audio_sink out.wav`. The `plug:` prefix handles format conversion (espeak emits 22050 Hz mono; the dmix sink is 16 kHz stereo).
- **Audio device sharing**: `dmix` allows multiple writers, but the daemon's gstreamer pipelines also use `reachymini_audio_sink`. Concurrent writes work via `plug:reachymini_audio_sink`; raw aplay to `default` fails with "Device or resource busy".

### What's NOT yet proven

- TTS coming from the actual conv-app realtime backend (HF / OpenAI / Gemini) — we used espeak as a smoke shortcut. This is M9 territory.
- Camera / vision inference end-to-end — M19 work.
- Wake-word detection — M7 work.

## Plan for the rest of the autonomous run

In order: M2 → M3 → M4 → M5 → M6 → M7 → M8 → M9 → M10 → M11 → M12 → M13. P3 milestones (M14-M16) if there's time. M17 / M18 / M19 woven in late.

STATUS.md gets updated after each milestone completes (or BLOCKS). Final summary at the end of the run.
