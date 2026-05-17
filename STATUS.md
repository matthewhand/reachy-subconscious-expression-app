# Build status — reachy_subconscious_expression_app

Last updated: 2026-05-17 (live; subconscious-body active; narrator running; M20.10 + M20.11 landed).

## Canonical milestone tracker

| # | Status | Milestone | Notes |
|---|---|---|---|
| M1 | ✅ | Study | Survey refs/ + installed apps. |
| M1.5 | ✅ | Motor smoke test (de-risk) | 3 phases passed on real hardware. |
| **M1.7** | ✅ | **Motor mutex safety (CRITICAL)** | 5-layer lock + Conflicts= + broker pattern. After 2026-05-16 incident. |
| **M1.8** | ✅ | **Motor watchdog (read-only)** | Joint-position poller @ 500ms; flags silent-fail. |
| M2 | ✅ | WebUI | FastAPI + HTMX + Alpine; 7 tabs on port 8082. |
| M3 | ✅ | Motion-desire schema + Pydantic | + announce_text + announce_voice + announce_engine. |
| M4 | ✅ | Primitive registry + discovery tools | 20 dances + 81 emotions; `pick_for_intent` + rule table. |
| M5 | ✅ | External-profile + desire-emitting tools | 6 fire-and-forget tools, JSON-line queue. |
| M6 | ✅ | Subconscious service v1 | Queue drainer + motion executor; wrapped in `motor_lock`. |
| **M6.5** | ✅ | **Auto-sleep when idle** | After 15s of empty queue: `goto_sleep + disable_motors`; re-energise on next desire. |
| M7 | ✅ | Wake-word integration (scaffold) | 9 bundled models, pymicro+pyopen; live mic test deferred. |
| M8 | ✅ | Guardian thread + sleep/wake lifecycle | Orchestrator + watchdog + WebUI /sleep /wake POST. |
| M9 | ✅ | Expression LLM | Gated thread + 3 backends (noop / hf / instructor). New `instructor` backend uses HF router with `google/gemma-4-26B-A4B-it` (audited 5/5 valid JSON, 1.2s avg). Live-verified: real `MotionDesire` objects from real HF for "WE WON THE GAME!" → amused/excited1, "I'm exhausted" → acknowledge/thoughtful1. 21 tests. |
| M10 | ✅ | MCP stdio proof-of-concept | FastMCP server with 2 tools + 2 resources. |
| **M11** | ⚠️ ROLLED BACK | Polish + boot integration | Caused the 2026-05-16 motor conflict; services disabled. Needs careful re-do. |
| M12 | ⬜ | Optional: start-asleep flag | |
| M13 | ⬜ | Home Assistant via MCP | Builds on M10. |
| M14 | ✅ | Skills system (markdown + YAML frontmatter, Claude-Code-style) | Filesystem-based registry; ships `announce_milestone` + `handoff_to_persona`. Skills are prompts the LLM reads + follows (not executable code). |
| **M14.1** | ✅ | **`list_skills` + `invoke_skill` tools in conv profile** | Two read-only tools wired via `external_profiles/.../tools.txt`; harness dry-run reports 12 LLM-visible tools; 10 contract tests in `tests/test_skill_tools.py`. |
| M15 | ⬜ | ~~Sandbox for skills~~ — OBSOLETE | Skills are markdown, not code; nothing to sandbox. Replaced by M14.1 / M14.2. |
| M16 | ⚠️ PARTIAL | WebUI cred management *(P3)* | 2026-05-17 Wave-5 QA fix: added `EnvironmentFile=-/home/pollen/reachy-boot/.env` to all 3 systemd units (body/webui/guardian) so credentials saved via `/credentials/set` actually reach `os.environ` for in-process consumers. Previously only subprocesses calling `parse_dotenv()` saw them. Requires `sudo cp systemd/reachy-subconscious-*.service /etc/systemd/system/ && sudo systemctl daemon-reload`. Broader cred-management UX still pending. |
| M17 | ⬜ | Cold-start primitive preload toggle | |
| M18 | ⬜ | Head-tracking subsystem | |
| M19 | ⬜ | Person-detect-on-wake "Human" greeting | |
| **M20** | ⬜ | **Notifications API + chat/sleep integration** | `/notify` endpoint live; chat-inject path pending (needs M11 redo). |
| **M21** | ✅ | **Notifications importance + ACK lifecycle (re-announce cap + dedupe tightening)** | High/critical notifications re-fire on subsequent idle ticks until ACKed; M21-fix 2026-05-17 caps re-fires at `MAX_REANNOUNCE_COUNT=3` (env `REACHY_MAX_REANNOUNCE`) with exponential backoff (60s → 180s → 540s, ratio 3), then flips `burnedin=True` so `peek_due_for_announce` filters the row out (still ACKable via `/notify/ack`). Coalesce key normalized (case-fold source, strip whitespace both sides). State persisted at `/tmp/reachy-coalesce-state.json` (env `REACHY_COALESCE_STATE_FILE`) so a flood pre-restart doesn't restart fresh. Content-hash observability (SHA-256 truncated 16 hex chars over normalized content) WARN-logs cross-source near-dupes within 5 min without blocking. Coalesce-skip logs throttled (1st + every 10th/100th/… inside a 10s window) so flood-floods don't blow journal volume. New endpoints `POST /notify/snooze/{id}` (default 1h) + `POST /notify/snooze_all` (default 30min); file-backed at `/tmp/reachy-notify-snooze.json` (env `REACHY_NOTIFY_SNOOZE_FILE`); auto-expires. 10 new contract tests (drainer +10) + 2 new HTTP-route tests; full suite 886 passed. |
| **M21.5** | ⬜ | **Non-urgent notify: silent signaling + chat-delivered** | Robot signals via emotions without TTS, CV-watches, excited-burst on detect, chat pre-prompt on engage. |
| **M20.6** | ✅ | **Last-mile notification → desire drainer** | Bridges `NotificationQueue` → `DesiresQueue` inside the subconscious tick. Singleton via M1.7 motor_lock (no new threads); 1 desire/tick rate cap; 60s (source,msg) coalesce; depth≥5 backpressure. 12 contract tests. Activate physically with `bin/reachy-restart.sh`. |
| **M20.7** | ✅ | **Custom voice + two-step "robotic intro" notifications** | `NotificationRequest.voice` (validated piper id), `intro` (3-state, auto on for remote sources `ha:`/`agent:`/`mcp:`/`rss:`/`weather:`/`system:`/`remote:`), `intro_text` override. Remote notifications produce TWO desires: espeak intro + piper content. 10 new contract tests (drainer suite 12→22; full suite 665→675). |
| **M20.8** | ✅ | **Quiet mode + batched non-critical notifications** | File-backed at `/tmp/reachy-quiet-until` (epoch int). Drainer skips low/medium/high while active; `critical` always bypasses (safety). On expiry with 2+ pending, fires ONE batched-summary desire ("You have N notifications: from L1: m1; …", capped at 5 + "and M more.", intent=alert/prosody=warm/intensity=0.5), marks all delivered+acked, opens fresh 30 min window. `GET/POST/DELETE /notify/quiet` routes + Signals-tab toggle with live Alpine countdown. 8 new contract tests (drainer 22→30; full 675→683). Activate physically with `bin/reachy-restart.sh`. |
| **M20.9** | ✅ | **LLM-summarised batch announcement (default on)** | M20.8 expiry-batch now feeds the queued non-critical items to the expression LLM (`gemma-4-26B-A4B-it`, instructor-TOOLS mode) and uses the returned one-sentence `BatchSummary` as `announce_text` instead of the rule-based concat. LLM failure → silent fallback to rule-based + WARN. File-backed toggle at `/tmp/reachy-batch-summary-llm` ("1"/"0", missing = default-on). New helpers `batch_summary_llm_active`/`set_batch_summary_llm`/`clear_batch_summary_llm` + `BatchSummary` schema + `summarise_batch_with_llm`. Three routes: `GET/POST/DELETE /notify/batch_summary_llm`. Signals tab adds a one-click toggle under the quiet-mode panel. 8 new drainer tests + 3 new webui-route tests (drainer 30→38; full 683→694). Activate physically with `bin/reachy-restart.sh`. |
| **M20.10** | ✅ | **Pre-announce wind-up gesture (intro attention pool)** | M20.7 hardcoded the intro desire's primitive to `thoughtful1`. Now picks from `INTRO_ATTENTION_POOL` keyed by source prefix (`agent:`→attentive1, `ha:`→curious1, `mcp:`→curious1, `rss:`/`weather:`→thoughtful1, `system:`/`remote:`→attentive1; `serious1` doesn't exist in the live emotions library, so `system:` falls back to attentive1). File-backed toggle at `/tmp/reachy-intro-pool-mode` ("fixed"/"by_source"/"random_pool", default `by_source`) chooses between legacy fixed mode, sender-shaped, and uniform pick across the dedup union. Three routes `GET/POST/DELETE /notify/intro_pool_mode` + Signals-tab three-button toggle. New helpers `intro_pool_mode_active`/`set_intro_pool_mode`/`clear_intro_pool_mode` + `_pick_intro_primitive` validates against the live registry so a missing primitive never enqueues. Unknown prefix → `INTRO_FALLBACK_PRIMITIVE` (attentive1). Activate physically with `bin/reachy-restart.sh`. |
| **M20.11** | ✅ | **Content-typed gesture during announce** | M20.7 hardcoded the content desire's primitive to the first `pool_for_mood(arousal=0.8)` entry. Now `NotificationClassification` gains optional `mood_category` (one of the 12 M4 categories) — the LLM prompt asks for it; `fallback_classification` derives a default via `_mood_for_intent(intent)` (alert→fearful, inform→curious, celebrate→joy, reminder→curious, question→curious, status→calm); the drainer routes the content primitive through `primitives_for(category)` validated against the live registry. M20.11.3 — `_build_batch_summary_desire` now picks its primitive from `BATCH_URGENCY_TO_MOOD[_dominant_urgency(items)]` so a backlog of `low`s gestures calm, a mixed `high`+`low` gestures curious, etc. Falls back to `thoughtful1` if a category has no live primitives. |
| **M20.12** | ✅ | **Per-notification LLM brief mode (default on)** | Extends the M20.9 batch-summary pattern to single notifications. When ON (default), each notification's spoken text is run through the expression LLM (`gemma-4-26B-A4B-it`, instructor-TOOLS) to produce a ≤140-char brief rephrase before TTS — replaces any sender-provided `spoken_announcement` so brevity wins. Silent fallback to `spoken_announcement` → `message` on any LLM failure (no HF token, network, validation) + WARN log; never goes silent. File-backed toggle at `/tmp/reachy-interpret-mode` ("1"/"0", missing = default-on). New helpers `interpret_mode_active`/`set_interpret_mode`/`clear_interpret_mode` + `InterpretedNotification` Pydantic schema (one field, `text: str` max_length=140) + `interpret_notification_with_llm(req, classified)`. Drainer integration in `_build_desire_from_notification` composes with M20.10 (intro pool) + M20.11 (content-typed gesture) — only WHAT is spoken changes, primitives still come from intent/mood. Three routes `GET/POST/DELETE /notify/interpret_mode` + Signals-tab toggle next to the batch-summary one. 8 new drainer tests + 3 new webui-route tests. Activate physically with `bin/reachy-restart.sh`. |
| **M22** | ✅ | **Better on-device TTS (piper + supertonic)** | WebUI Voice tab with engine selection + live preview. |
| **M22.5** | ✅ | **Notification + paired aphorism transition** | Every /notify chains an aphorism in a *different* voice. |
| **M22.6** | ✅ | **Volume max-on-start** | `ExecStartPre=bin/maybe-max-pcm.sh` on the body service runs `amixer -q sset PCM 100%` (control verified on this card). Helper always exits 0 (safe if amixer/PCM missing). Opt-out: set `REACHY_TTS_VOLUME_OPTOUT=1` (also accepts true/yes/on, case-insensitive) in the unit's `Environment=` line for headphone use. Wave-3 QA re-implement: was previously only baked in via a manual `alsactl store`, would not survive a fresh Pi or `alsactl --reset`. |
| **M22.7** | ✅ | **Parallel TTS synth + headstart-before-wake** | Synth runs in a thread pool alongside motion; EMA per-voice latency tracker; delays wake when synth > motion. |
| **M23** | ⬜ | **CV gender + species detection + named greetings** | Matthew/Julie/Poopy prefix on announcements. |
| **M24** | ⬜ | **QA fan-out** | Parallel agents: tests + docs + functionality. Runs after all others. |
| **M25** | ⬜ | **Idea-research fan-out + scored shortlist** | Runs after M24. |
| **M26** | ✅ | **Personas: name + attitude + voice + announce-on-switch** | 8 personas baked in (Nabu/Lex/Luna/Mycroft/Computer/Casey/Homie/Boris); WebUI Personas tab; 13 contract tests. |
| **M27** | 🔨 | **Reachy mood model (valence / arousal / engagement)** | Foundation DONE: 12 categories + all 101 primitives tagged + `pool_for_mood`. Live mood updates from chat/idle still pending. |
| **M28** | ✅ | **Off-device TTS engine + selectable** | OpenAI-compatible /v1/audio/speech engine available + operator-selectable via `REACHY_TTS_ENGINE=network` or `/tmp/reachy-tts-engine.txt`; auto-cascade piper → supertonic → espeak floor. Stage-directions are global env-only (`REACHY_TTS_NETWORK_INSTRUCTIONS`); per-utterance stage-directions are a future extension. |
| **M29** | ⬜ | **OpenAPI → MCP bridges via mcp-openapi-proxy** | Cloned + installed + smoke-tested against HA (23 tools, 679 states). WebUI tab to register any OpenAPI spec → MCP tools. |
| **M30** | ✅ | **HA tools in conv profile (TDD-first)** | 3 tools (`get_states`, `call_service`, `render_template`); 18 contract tests; live-verified against HA: 28 lights detected, template "10 lights on, 8 off" rendered. |
| **M29.1** | ✅ | **MCP server registry + WebUI toggle + per-server prompt fragments** | 13 preloaded servers from mcp-openapi-proxy examples; toggle on/off + edit prompt fragment; aggregated addendum visible live in the new MCP Bridges tab. 22 contract tests, TDD-first. State at `external_profiles/.../mcp_servers_state.json`. |
| **M30.5** | ✅ | **LLM + MCP test harness (no motors, no TTS) + live MCP→HA chain** | `bin/llm_test_harness.py` with `--mcp-bridge` + `--invoke`. Refactored into `llm_harness.py` package module. Live-verified: 23 HA tools discovered through stdio proxy, `post_template` rendered "10 lights on" via MCP. 25 contract tests including a gated live-bridge smoke. |
| **M29.2** | ✅ | **${ENVVAR} expansion + registry-driven launch** | New `mcp_launch.py` with `expand_env_value` / `expand_env_dict` / `resolve_server` returning fully-resolved `LaunchConfig`. `MissingEnvVar` names exactly which var/field is unresolved. Harness's hardcoded `home_assistant` special-case removed; bridge is now a preloaded registry entry (14 total). 25 contract tests in `test_mcp_launch.py`. |
| **M29.3** | ✅ | **Per-tool whitelist/blacklist filtering** | `MCPRegistry.set_tool_filter(server, mode, tools)` persists `{mode: "whitelist"\|"blacklist"\|"none", tools: [...]}`. `_apply_tool_filter` runs after `list_tools()`. Empty whitelist = explicit lockdown. UI: radio mode + comma-separated tool list in the bridge-edit panel. |
| **M29.4** | ✅ | **Add custom MCP server + Test button** | New routes `POST /mcp_bridges/{add_custom,remove,test,tool_filter}`. Test button briefly launches the bridge, lists tools, reports verdict (timeout 30 s). Add-custom form with id / display_name / command / args / env_json / prompt_fragment. 20+ route tests in `test_webui.py`. |
| **M36** | ✅ | **Motor controller state in UI** | File-backed contract at `/tmp/reachy-motor-state.json`; atomic JSON writes from `motion_executor` at wake / play-start / completion. WebUI Signals tab renders current primitive + remaining time + queue depth + completion counter. Layout headroom kept for a planned 3D model widget. New `subconscious/motor_state.py` module + 9 contract tests. |
| **M41** | ✅ | **3D Reachy Mini in the Signals tab** | Live URDF render embedded in the Signals tab, mirroring head + antenna joints from the watchdog over `/ws/state`. Assets: `reachy-mini.urdf` + 41 STL meshes (17 MB, Apache-2.0) copied from reachy-mini-desktop-app; three.js 0.181 + urdf-loader 0.12.6 vendored under `static/vendor/` (944 KB, ESM + import map, no bundler). New file-backed contract at `/tmp/reachy-joint-positions.json` (write_joint_positions / read_joint_positions in motor_state.py); watchdog publishes every 500 ms; signals_snapshot reads best-effort. Lazy boot (IntersectionObserver + 1.5 s delay) so the e2e screenshot capture isn't blocked by an active WebGL context. Verified head-tuple width = 7 (yaw_body + stewart_1..6) per the reachy_mini SDK. Deferred: passive Stewart joints (leg rods will float at large head poses), theming, idle camera tween. 15 contract tests in `test_3d_rendering.py`. |

Legend: ✅ done · 🔨 in progress · ⬜ todo · 🚧 BLOCKED · 🔥 priority · ⚠️ rolled back.

## Current host state

| Service | Status |
|---|---|
| `reachy-mini-daemon` | active |
| `reachy-subconscious-webui` | active (port 8082) |
| `reachy-subconscious-body` | active (motor_locked, motors at rest between fires) |
| `reachy-mini-conversation` | stopped + disabled (post-M11 incident) |
| Narrator daemon | active, 2-min cadence, 3-voice broadcast |

## Tests

**744 passing across 32 test files** (full suite via `pytest --ignore=tests/e2e -q`). The breakdown below is the original M14 baseline; many files have grown since. M41 added a 15-test `test_3d_rendering.py` covering static-asset presence, HTTP delivery for the URDF + three.js bundle + meshes, the `joint_positions` field in `/ws/state`, and the canvas + script tags in the Signals page HTML. M20.8 added 8 tests to `test_notification_drainer.py` (22→30) covering the quiet-mode skip / critical-bypass / expiry-batch / 5-item cap / mark-delivered / fresh-window / helpers-roundtrip contracts. M20.9 added 8 drainer tests (30→38) covering the LLM toggle helpers + the summariser fallback paths + the LLM-vs-rule-based selection in the batch desire, plus 3 webui-route tests for `GET/POST/DELETE /notify/batch_summary_llm`. M20.10 + M20.11 added 23 drainer tests (38→61) covering the source→primitive mapping for the intro pool (parametrised across agent/ha/system + unknown→fallback), the file-backed toggle roundtrip (fixed/by_source/random_pool, garbage→default), the classifier's new `mood_category` field (parametrised across all 6 NotifyIntents), `_build_desire_from_notification`'s pool_for_mood routing for celebrate/alert/missing-mood, and `_build_batch_summary_desire`'s dominant-urgency routing — plus 4 webui-route tests for `GET/POST/DELETE /notify/intro_pool_mode`.

Baseline (M14-era):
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
| test_motor_lock.py | 11 |
| test_motor_watchdog.py | 8 |
| test_tts_engines.py | 12 |
| test_primitive_tags.py | 14 |
| test_tts_latency.py | 7 |
| **TOTAL** | **188** |

| **M9 v2** | ✅ | **Expression LLM: instructor + gemma-4-26B-A4B-it + vocabulary constraint** | 3 backends: noop/hf/instructor. instructor uses HF router with structured-output guarantee; primitive vocabulary now constrained to registry. Live-verified emit valid `MotionDesire` with real primitive names. 21 tests. |
| **M29.6** | ✅ | **Raw mcpServers JSON base + overlay** | User pastes a Claude-Desktop-style JSON; toggled-on registry entries overlay (enabled wins). Two-column UI: base ↔ live aggregate. 15 new tests. |
| **M31 v2** | ✅ | **Dynamic latency probe + auto-tier** | Per-model Test + "probe all + retier" buttons; measurements overlay the static tiers; persisted to `llm_latency_state.json`. 6 new tests. |
| **M32** | ✅ | **Haystack entity search + home_assistant_find_entity** | BM25 over HA entities; LLM resolves "dining room light" → `light.dining_room` autonomously. ~1.1 MB disk; no embedding model. 11 tests. |
| **Maturity sweep** | ✅ | **4-agent audit → P0/P1 fixes (Wave 5 of overnight push)** | 22 fixes across LLM/MCP/UI: env-overridable HF router URL, hint fields on HA errors, hf_token helper with PermissionError vs FileNotFoundError, personas header bug, 9-tab smoke param. |
| **M49.6 + M49.10** | ✅ | **Bearer-token auth + 3 sensitivity tiers + grace-period mode** | Closes 4 of critic 4's 5 CRITICAL findings (the unauth-RCE-via-MCP-add is M49.7). New `webui/auth.py` module with `require_tier(tier)` dependency factory; every route in `server.py` now wears a tier (public / family / admin). Envvars: `REACHY_TOKEN` (family-tier shared secret), `REACHY_ADMIN_TOKEN` (admin-tier, falls back to `REACHY_TOKEN`), `REACHY_AUTH_MODE` (`enforce` default / `warn` for migration / `off` for dev). Localhost (127.0.0.1 / ::1) clients always bypass — on-box `curl` keeps working. M49.10 refuse-to-start guard (`auth.assert_safe_startup`) blocks `0.0.0.0` + no-token + enforce. `warn` mode logs `AUTH_WARN: would_have_blocked ip method path tier=X reason=Y` for every would-block. Existing 800+ tests run with `mode=off` via the project-root `tests/conftest.py` autouse fixture; new `tests/test_auth_tiers.py` covers the new behavior (33 cases, public/family/admin matrix + loopback bypass + warn + refuse-to-start). |
