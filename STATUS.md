# Build status — reachy_subconscious_expression_app

Last updated: 2026-05-16 (autonomous run starting after M1.5).

## Canonical milestone tracker

| # | Status | Milestone | One-line |
|---|---|---|---|
| M1 | ✅ | Study | Survey refs/ + installed apps. |
| **M1.5** | ✅ | **Motor smoke test (de-risk)** | All 3 phases passed on real hardware 2026-05-16 03:56. |
| M2 | ✅ | WebUI on stock conv app | FastAPI + HTMX + Alpine, 6 tabs, port 8082. **Running as systemd service.** |
| M3 | ✅ | Motion-desire schema + Pydantic | 24 contract tests; extra-fields forbidden; intensity/duration bounds. |
| M4 | ✅ | Primitive registry + discovery tools | Rule-table v1 maps (intent, prosody) → primitive; 15 tests incl. live-lib smoke. |
| M5 | ✅ | External-profile with desire-emitting tools | 6 tools (desire_intent/dance/emotion, list_dances/emotions, sleep) + JSON-line queue. Live conv-app integration deferred to M11. |
| M6 | ✅ | Subconscious service v1 | Live: queue drained, `amused/energetic` → `enthusiastic1` played on real robot. 18 tests. |
| M7 | ✅ | Wake-word integration | 9 bundled models, pymicro+pyopen libs, listener scaffold + 13 tests. Live mic test deferred to M11. |
| M8 | ✅ | Guardian thread + sleep/wake lifecycle | Orchestrator + inactivity watchdog + WebUI /sleep /wake POST + 14 tests. Live integration in M11. |
| M9 | ✅ | Expression LLM | Gated + JSON parser + noop default + HF inference backend (EXPRESS_LLM_MODE=hf). 14 tests. |
| M10 | ✅ | MCP stdio proof-of-concept | FastMCP server with 2 tools + 2 resources. 7 tests. |
| M11 | 🔨 | Polish + boot integration | |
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

## M2 — WebUI ✅

Stack: FastAPI + Jinja2 + HTMX + Alpine.js (vanilla, CDN-loaded). Sidecar on port 8082. No conv-app modifications.

| Sub | What | Result |
|---|---|---|
| M2.1 | FastAPI scaffold + websocket + Jinja + uvicorn entry | ✅ `python -m reachy_subconscious_expression_app.webui` |
| M2.2 | Overview tab | ✅ ASCII diagram, badge legend, milestone table parsed from STATUS.md |
| M2.3 | Wake-words tab | ✅ 9 wake-words listed (alexa, hey_luna, …) + 1 stop-word |
| M2.4 | Backends tab | ✅ 4 backends (HF default, OpenAI, Gemini, Ollama) with badges |
| M2.5 | Tools tab | ✅ 3-column split: conscious / subconscious / guardian, with badges |
| M2.6 | Prompts tab | ✅ 2 editable textareas; POST /prompts/save writes to disk |
| M2.7 | Live-signals tab | ✅ WebSocket `/ws/state` pushes 1 Hz; reads `/tmp/announce/last.ts` |
| M2.8 | systemd unit | ✅ `reachy-subconscious-webui.service` enabled + active |

**Tests**: `tests/test_webui.py` — 20 contract tests, all passing.

**Visual inspection** (curl-based, no headless browser installed):
- All 6 tabs return HTTP 200 with valid HTML.
- CSS (5.4 KB) loads at /static/style.css.
- HTMX + Alpine.js load from unpkg CDN.
- POST /prompts/save round-trip verified — writes to disk and grep finds the change.
- WebSocket /ws/state pushes JSON at 1 Hz including milestone status.

**Quality bar conformance**:
- All files <300 LOC. Longest: `state_source.py` 220 LOC.
- Type hints on every public function.
- Logger calls on prompt-save success and on errors.
- try/except around IO (prompt file write, status parse).
- 20 contract tests cover schema (Milestone, WakeWord, Backend, Tool, Prompt) + routes.

**URL**: http://reachy-mini.local:8082/ (or http://10.0.0.x:8082/ from another device on the LAN).

## Plan for the rest of the autonomous run

In order: M2 → M3 → M4 → M5 → M6 → M7 → M8 → M9 → M10 → M11 → M12 → M13. P3 milestones (M14-M16) if there's time. M17 / M18 / M19 woven in late.

STATUS.md gets updated after each milestone completes (or BLOCKS). Final summary at the end of the run.
