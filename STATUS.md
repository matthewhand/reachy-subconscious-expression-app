# Build status — reachy_subconscious_expression_app

Last updated: 2026-05-16 (autonomous run; post-incident; motor services stopped).

## Canonical milestone tracker

| # | Status | Milestone | Notes |
|---|---|---|---|
| M1 | ✅ | Study | Survey refs/ + installed apps. |
| M1.5 | ✅ | Motor smoke test (de-risk) | All 3 phases passed on real hardware. |
| **M1.7** | ✅ | **Motor mutex safety (CRITICAL)** | **NEW** — 5-layer lock, Conflicts=, broker pattern. After 2026-05-16 incident. |
| M2 | ✅ | WebUI on stock conv app | FastAPI + HTMX + Alpine, 6 tabs, port 8082. Read-only state. |
| M3 | ✅ | Motion-desire schema + Pydantic | + `announce_text` field (M1.7 broker). |
| M4 | ✅ | Primitive registry + discovery tools | `list_dances()`, `list_emotions()`, `pick_for_intent()` rule table. |
| M5 | ✅ | External-profile + desire-emitting tools | 6 fire-and-forget tools, JSON-line queue. |
| M6 | ✅ | Subconscious service v1 | Queue drainer + motion executor. Now wrapped in `motor_lock`. |
| M7 | ✅ | Wake-word integration (scaffold) | 9 bundled models, pymicro+pyopen, listener thread. Live mic test deferred. |
| M8 | ✅ | Guardian thread + sleep/wake lifecycle | Orchestrator + watchdog + WebUI /sleep /wake POST. |
| M9 | ✅ | Expression LLM | Gated + HF inference backend (EXPRESS_LLM_MODE=hf). |
| M10 | ✅ | MCP stdio proof-of-concept | FastMCP server with 2 tools + 2 resources. |
| **M11** | ⚠️ ROLLED BACK | Polish + boot integration | Conv-service + subconscious-body were started simultaneously → motor conflict → user shut robot off. **Services now disabled.** Needs careful re-do with M1.7 in place. |
| M12 | ⬜ | Optional: start-asleep flag | |
| M13 | ⬜ | Home Assistant via MCP | Builds on M10. |
| M14 | ⬜ | Skills system *(P3)* | |
| M15 | ⬜ | Sandbox for skills *(P3)* | |
| M16 | ⬜ | WebUI cred management *(P3)* | |
| M17 | ⬜ | Cold-start primitive preload toggle | |
| M18 | ⬜ | Head-tracking subsystem | |
| M19 | ⬜ | Person-detect-on-wake "Human" greeting | |
| **M20** | ⬜ | **Notifications API + chat/sleep integration** | NEW — POST /notify; chat: inject into LLM; sleep: wake + announce. |
| **M21** | ⬜ | **Notifications importance + ACK lifecycle** | NEW — urgency scoring; urgent loops CV+announce until ACK'd. |
| **M1.8** | ✅ | **Motor watchdog (read-only)** | NEW — joint-position poller @ 500ms inside subconscious; flags silent-fail. |
| **M22** | ✅ | **Better on-device TTS (piper + supertonic)** | DONE — both engines installed + working; WebUI Voice tab with engine selection + live preview. |
| **M23** | ⬜ | **CV gender + species detection + named greetings** | NEW — Matthew/Julie/Poopy prefix on announcements. |
| **M24** | ⬜ | **QA fan-out** | NEW — parallel agents: tests + docs + functionality audit. Runs after all others. |
| **M25** | ⬜ | **Idea-research fan-out + scored shortlist** | NEW — survey refs + external, score value/effort. Runs after M24. |

Legend: ✅ done · 🔨 in progress · ⬜ todo · 🚧 BLOCKED · 🔥 priority · ⚠️ rolled back.

## Current host state (safe to power robot on; nothing will move)

| Service | Status |
|---|---|
| `reachy-mini-daemon` | active (idle; no WS clients) |
| `reachy-subconscious-webui` | active (no motor access) |
| `reachy-mini-conversation` | **stopped + disabled** |
| `reachy-subconscious-body` | **stopped + disabled** |
| `/tmp/reachy-desires.jsonl` | empty |
| `/tmp/reachy-motor.lock` | not held |
| Background idle watcher | terminated |

## Tests

**147 passing across 8 test files:**
| File | Tests |
|---|---:|
| test_schema.py | 24 |
| test_primitives.py | 15 |
| test_webui.py | 20 |
| test_desire_tools.py | 13 |
| test_subconscious.py | 18 |
| test_wakewords.py | 13 |
| test_guardian.py | 14 |
| test_expression_llm.py | 14 |
| test_mcp_server.py | 7 |
| **test_motor_lock.py** | **11** ← M1.7 |
| TOTAL | **149** |

## Git history (this autonomous run)

```
M10: MCP stdio proof-of-concept + 7 tests
M9:  Expression LLM — gating + HF inference + 14 tests
M8:  Guardian orchestrator + sleep/wake + 14 tests
M7:  wake-word integration — 9 models, registry + listener + 13 tests
M6:  subconscious service v1 — live motion from queue drain
M5:  external profile + 6 desire-emitting tools + JSON-line queue
M4:  PrimitiveRegistry + rule-table intent mapping + 15 tests
M3:  MotionDesire / MotionPlan Pydantic schema + 24 tests
M2:  WebUI scaffold (FastAPI + HTMX + Alpine)
.gitignore + cleanup
Add announce tool (since refactored to broker pattern in M1.7)
M1.5: motor smoke test passed (phases a,b,c)
```

## M1.7 details (the safety layer)

`reachy_subconscious_expression_app/motor_lock.py`:

```python
with motor_lock(name="subconscious-body"), ReachyMini() as r:
    ...   # anything touching motors goes inside both contexts
```

Five layers, any one of which prevents a 2026-05-16-style conflict:

| Layer | What | Status |
|---|---|---|
| L1 | systemd `Conflicts=` between conv + subconscious-body units | ✅ installed |
| L2 | `fcntl.flock` exclusive on `/tmp/reachy-motor.lock` | ✅ |
| L3 | Daemon `RobotAppLock` HTTP probe (optimistic; strict opt-in via `REACHY_REQUIRE_DAEMON_FREE=1`) | ✅ |
| L4 | Single-broker pattern: only subconscious owns `ReachyMini`. `bin/announce.py` refactored to enqueue. | ✅ |
| L5 | Heartbeat file `/tmp/reachy-motor-heartbeat.json` updated every 2s; lock checks no fresh peer | ✅ |

Tests: 11, covering acquire/release, peer-blocks-self, stale-heartbeat-ignored, same-process-sequential, cross-process (multiprocessing fork), daemon-probe-strict-vs-optimistic.

## What's safe to do next (when you're back)

- Read this file + ~/reachy-boot/DESIGN.md for the M20-M25 specs.
- Re-enable services with **only one** motor-owner active at a time. Recommended order:
  1. `sudo systemctl start reachy-subconscious-body.service` (gets `motor_lock`).
  2. With body running, conv service cannot start (systemd `Conflicts=` will fail).
  3. To switch: `systemctl stop reachy-subconscious-body && systemctl start reachy-mini-conversation`.
- M22 piper-TTS is the highest-value next milestone — improves every announce, no motor risk.
- M11 redo (boot integration) can wait until we've decided the architecture: do we run conv app AND subconscious-body, or only one? See M11 RBC notes in DESIGN.md.

## Known issues / debt

- `M11` rolled back; conv service has env drop-in still installed but service is disabled.
- Wake-word listener has no live audio test (need someone to actually say "okay nabu").
- Expression LLM `hf_llm` backend not verified against a live HF endpoint (only the noop is tested).
- WebUI `/sleep` and `/wake` POST endpoints write to a file but the guardian isn't running as a service to consume them.
- conv app still has `subconscious-profile.conf` drop-in pointing to our profile/tools dirs; this is harmless while conv service is disabled but should be flagged when re-enabling.
