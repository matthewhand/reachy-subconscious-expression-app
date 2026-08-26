# DOCS-HONESTY — deep-dive review of `fix/token-burn-27aug` (HEAD `f2c9f88`)

Reviewed: 2026-08-26, on review branch `cursor/docs-honesty-check-fb64` (cut from
`f2c9f88`, not merged). Method: full read of README / STATUS / ROADMAP / DEVELOPER /
docs/*, code verification of every checkable claim, off-robot test run in a fresh
venv, and three targeted audits (architecture, WebUI surface, token call sites).

Constraints honoured: **no `POST /wake` was issued, no motors were driven, no
secret values were read or printed.** Env vars are referred to by name only.
`OPENAI_API_KEY` in this repo is the **SDK env-var name carrying the LiteLLM
proxy bearer** — it is *not* an api.openai.com key, and nothing below should be
read as claiming one exists.

---

## 1. Verdict table — works as documented?

| # | Claim (doc) | Verdict | Evidence / notes |
|---|-------------|---------|------------------|
| 1 | Operator home `/glance`, kiosk default, no Overview, no Live tabs (README) | **Yes** | `webui/routers/home.py`, `glance.py`; `/overview` 307s away; `NAV_GROUPS` empty. Nuance: Puppet **is** still a fourth tile on the mode pad (`glance.html` 84–97) — STATUS's "navbar overlay only, not a fourth tile" is outdated. |
| 2 | `/lab` Deck / Rhythm / Mood Pad / Copilot, flask icon, "simulated except Rhythm's night-volume apply" (README) | **Yes** | `webui/routers/lab.py`; Rhythm applies via `POST /night_volume` → `audio/night_volume.py` (real ALSA volume scheduling). Caveat: `lab.py` module docstring still says nothing mutates robot state — stale since Rhythm graduated (`0925ce1`). |
| 3 | `POST /look_at` one-shot, `GET /camera/latest.jpg`, `POST /camera/capture` no-motors, honest `{ok:false, reason}` | **Yes** | `webui/routers/control.py` 397–528. Minor: some failure envelopes use `error` instead of `reason`. |
| 4 | Guard camera privacy gate: 403 unless engaged, re-checked per frame | **Yes** | `guard_stream.py` 27–45 (entry), `server.py` 1301–1316 (per-frame re-check). |
| 5 | `POST /notify` HA-shaped; MQTT queue backend via `MQTT_HOST` | **Yes** | `routers/notifications.py` 88–125; `notifications/nqueue.py` 577–619. |
| 6 | Settings — Core; Voice tab WIP; announcement TTS gate default OFF | **Yes** | `settings.html` 60; `server.py` 412; `tts/gate.py`. |
| 7 | MCP bridges "HA + 13 popular APIs" | **Yes** | Exactly 14 entries in `data/mcp_servers_starter.json`. |
| 8 | Skills playbooks incl. `announce_milestone`, `handoff_to_persona` | **Yes** | 7 bundled skills exist (docs name only 2 — undersell, not oversell). |
| 9 | Hermes async agents: external API, SSE, inject-or-queue completion | **Yes** | `agents/hermes.py`, `agents/completion_handler.py`, `routers/agents.py`. |
| 10 | 101 tagged primitives, 8 wake-word personas | **Yes** | `expression/primitive_tags.TAGS` == 101; `identity/personas.PERSONAS` == 8 (Nabu…Boris). |
| 11 | Vision LLM "OFF, ships dark" | **Yes** | `guard/vision_llm.py:279` `is_enabled()` default OFF. |
| 12 | Two deploy modes + file motor-lock cross-mode mutex | **Yes** | `folded_app.py` (standalone, WebUI is a *separate* systemd process), `main.py` (daemon-managed, WebUI in-process thread), `core/motor_lock.py` flock. |
| 13 | Guard patrol, backoff, intruder lock-on, blacklist, guard-on-boot | **Yes** (structurally) | `guard/patrol.py`, `guard/vision.py`, orchestrator `guardian-guard-patrol` thread. Live behaviour not exercised here (no motors). |
| 14 | Wake-word deaf-curve, idle mode, sleep volume fade | **Yes** (structurally) | `wakewords/sensitivity.py`, orchestrator inactivity timer, volume-fade threads. |
| 15 | "Three threads, one process" (README §Three threads) | **Partial** | Accurate as a *role* diagram only. Reality: guardian **is the main thread** plus ~10 helper threads (wake-listener, requests poller, inactivity, supervisor, agent watcher, active-mode, patrol, watchdog, power, TTS pool…); standalone mode is **two processes** (folded app + WebUI sidecar). |
| 16 | Expression LLM "ambient-emits desires when the conscious is silent" (README) | **No — inverted** | `subconscious/expression_llm.py`: fires when conversation is **engaged and producing new transcript words** (word threshold + throttle). Silence gaps are filled by the separate `MicroExpressionEmitter`. |
| 17 | Six-state lifecycle as live behaviour (docs/STATE_MACHINE.md diagrams) | **Partial** | States and transitions exist in `subconscious/state_machine.py`, but in the folded path only SLEEPING / IDLE / LISTENING are ever driven; THINKING / SPEAKING / MUTED are never transitioned to by any production caller. |
| 18 | "Suite fully green (1848 tests)" (STATUS) / "2,689 tests" (README) | **No — both stale** | Actual collection at `f2c9f88`: **3,798 tests** (+10 modules needing robot-only deps). Off-robot fresh venv: 3,475 passed / 259 failed — failures trace to robot-local artifacts (wakeword ONNX models, cv2, meshes, the robot's vendor `reachy_mini_conversation_app` tree). Green is an **on-device-only** claim; the repo is not hermetically green and the counts in both docs are wrong. |
| 19 | "33 E2E browser tests" (README) | **Partial** | 36 collected now. |
| 20 | STATUS git section: "branch master, clean, **not pushed**, github at 6b8ee64" | **No — stale** | This content *is* pushed, as `fix/token-burn-27aug` on GitHub. STATUS was refreshed mid-branch (`0122978`) but the git-state table wasn't. |
| 21 | `docs/OPERATIONAL_MODES.md` "data lives in `motor_groups.py`" | **Partial** | Real path is `core/motor_groups.py`; the module is descriptive, enforcement lives in the orchestrator + motor lock. |
| 22 | Conversation is live / speaking (README tone) | **No** (per STATUS itself) | STATUS §"In progress" is the honest source: HF realtime startup has been aborting; hook now retries; transcript stays empty until a session is live. README still reads as if conversation works reliably — STATUS even flags this about the README. Unverifiable off-robot (vendor tree mismatch, no credentials); treat as **not reliably speaking** until `/transcript` shows a real session. |

---

## 2. Architecture as it actually is (this branch)

One robot process (folded or daemon-injected), file-based IPC, sidecar or
in-process WebUI:

```
Process: folded_app (systemd) or daemon-injected main.py
  main thread ............ Guardian.run() — lifecycle, wake/sleep, request-file poller (~1s)
  wake-listener .......... on-device wake-word mic loop (Sleep-only arming)
  guardian-* helpers ..... inactivity timer, subconscious supervisor, agent watcher,
                           active-mode loop, boot workers, guard patrol (when engaged)
  subconscious thread .... drains /tmp/reachy-desires.jsonl (flock'd JSONL), owns motors
                           + announcement TTS (engines → audio_sink); spawns
                           expression-llm thread, motor-watchdog, power controller
  conv-loop thread ....... InProcessConsciousHook → ConvManager: transplants the stock
                           conversation app, strips ALL OPENAI_* env inside a
                           snapshot/restore envelope, forces HuggingFaceRealtimeHandler
WebUI ................... standalone: separate systemd process on :8082
                           daemon mode: in-process "webui" thread
Control channel ......... WebUI POST /wake etc. write a VERB FILE
                           (/tmp/reachy-guardian-request.txt); guardian polls it.
                           No HTTP reaches the guardian directly.
```

Token flow on this branch (names only):

- **`OPENAI_API_KEY` = LiteLLM proxy bearer.** Consumers must pair it with
  `OPENAI_BASE_URL`/`OPENAI_API_BASE`. The harness now **fails closed** without a
  base URL (`llm/llm_harness.py` 346–370, commit `37c127b`) instead of letting the
  SDK default to api.openai.com.
- **`HF_TOKEN` = Hugging Face bearer** for realtime chat and the HF-router
  analysis models. HF realtime resolves it from config/env/hub-cache **only**,
  refuses empty and `sk-`-shaped tokens, and no longer sends a `DUMMY` key
  (`conversation/huggingface_realtime.py` 38–121, commit `f2c9f88`).
- The conv envelope (`conscious/conv_manager.py` 96–196) unsets every `OPENAI_*`
  var for the session and monkeypatches the stock handler, so the stock OpenAI
  realtime path cannot run with the LiteLLM bearer while a managed session is up.
- All notification/expression analysis calls either use the explicit
  LiteLLM-compat endpoint (base **and** key required, else `None`) or the HF
  router with an explicit base URL, and **fall back to rules** on any failure
  with health tracking (`llm/health.py`, dashboard chip).

## 3. What is only PARTIALLY done — and what completes it

### P1. Token-burn perimeter (the branch's namesake) — partial but effective
Closed: harness → api.openai.com default (fails closed, 10/10 new tests pass
off-robot); HF realtime → LiteLLM/`DUMMY` bearer (guard logic verified by read;
its 8 new tests import the robot's vendor tree and cannot run off-device).
**Still open:**
- `llm/llm_models.hf_token()` does **not** refuse `sk-`-shaped tokens — a LiteLLM
  bearer copied into `HF_TOKEN` (or the hub cache) would be sent to the HF router
  by the expression selector, notify classify/batch/interpret fallbacks, and the
  WebUI model probes. One chokepoint fix covers all of them.
- `conversation/backend_selector.py` defaults `CONVERSATION_BACKEND` to `openai`
  → stock handler. Unused in-tree, but a landmine for any future caller running
  outside the sanitizing envelope.
- `core/credentials.py` catalog has no `OPENAI_BASE_URL` entry and still
  describes `OPENAI_API_KEY` as realtime-conversation auth (lines 137–139) —
  exactly the misunderstanding the branch exists to kill.

### P2. Conversation actually speaking — mitigated, not proven
The hook now distinguishes thread-alive from session-alive (conv-alive heartbeat,
30s window, 45s start grace) and restarts zombie threads; vendor `run()` returns
are retried every 5s (`conscious/hook.py` 89–147). That fixes the "wake was a
no-op" failure mode but **does not prove a session completes**. The LiteLLM
classify 401 is a **proxy/credential issue at runtime, not a code defect**: the
code path requires base+key, falls back to rules, and surfaces the failure on the
health chip. **Completes it:** valid proxy bearer + base URL in the on-device
`.env`, then a real session with a non-empty `GET /transcript` and
`GET /llm/health` classify=ok. Nothing further to write until that on-device
check runs. Note the 5s retry loop will re-attempt session startup indefinitely
while broken — cheap per-attempt, but worth telemetry if credits are metered.

### P3. `tts/barge_in.py` — deliberately unwired, zero coverage
335 lines, imported by nothing, tested by nothing, docstring says "deliberately
unwired". **Completes it:** wire `BargeInPlayer` in as the sink used by
`motion_executor`/`audio_sink` speak paths with a VAD-driven `cancel_playback()`
trigger (single mic reader constraint is already respected in its design), plus
tests. Alternatively delete it and keep the design note — carrying dead code in a
"what ships is what's documented" repo is itself a docs-honesty liability.

### P4. Voice unification Phase 3 — WIP by declaration, banner correct
Phases 0–2 shipped (verified: persona voice sync, system-capability policy,
matrix endpoint). Phase 3 banner-removal criteria (`docs/VOICE_UNIFICATION.md`)
are not met and the WIP labels are honestly present in the UI. **Completes it:**
the three criteria as written — provider-family parity or honest copy, single
truthful voice chip, operator E2E checklist with gate ON.

### P5. Docs freshness — several load-bearing staleness points
Test counts (both docs), STATUS git-state table, STATUS Puppet-tile line,
README "expression LLM when silent" (inverted), README "three threads" (role
diagram presented as thread census), `OPERATIONAL_MODES.md` motor_groups path,
`lab.py` docstring ("nothing mutates state" — false since Rhythm),
dead Settings → Display 2D-HUD toggle still present (ROADMAP #6 undecided),
README "33 E2E" (36). None are dangerous; together they erode trust in the
otherwise unusually honest STATUS discipline.

## 4. Three next moves (direction, not implementation)

1. **Close the token perimeter at its chokepoints.** Refuse `sk-` shapes in
   `llm_models.hf_token()` (one edit guards expression, notifications, and WebUI
   probes at once), make `backend_selector` fail closed instead of defaulting to
   the stock OpenAI handler, and fix the credentials catalog: add
   `OPENAI_BASE_URL`, reword `OPENAI_API_KEY` as "LiteLLM proxy bearer (never
   sent to api.openai.com)". Small, contained, and it converts the two tip
   commits from incident fixes into an actual policy.

2. **Prove speech on-device; treat the 401 as ops, not code.** Refresh the
   LiteLLM proxy token in the on-device `.env` (classify 401), confirm `HF_TOKEN`
   resolves, run one real wake→talk→sleep session, and accept only on non-empty
   `/transcript` + healthy classify chip. Until that passes, keep STATUS's "not
   reliably speaking" line and soften the README's conversational present tense —
   the README is the publish-facing surface and currently oversells.

3. **One docs-truth commit + a barge-in decision.** Sweep the §P5 list in a
   single pass (counts, git state, expression-LLM sentence, three-threads
   wording, motor_groups path, lab docstring), and make the ROADMAP call on the
   two hanging artifacts: wire `barge_in.py` or delete it; remove the dead 2D-HUD
   toggle or re-attach it to Signals. Both are "decide, then 30-line change"
   items whose cost is entirely in the deciding.

---

*Review artifacts: off-robot venv run at `f2c9f88`: 3,798 collected, 3,475
passed, 259 failed (robot-local artifacts), 56 skipped; new harness guard tests
10/10 pass off-robot; HF-token guard tests require the robot's vendor tree.*
