# UI/UX design & runtime behaviour report

**Scope:** Current-state inventory of the operator WebUI and the runtime
behaviours that shape perceived UX — especially sequencing and mitigations for
**motor conflicts** and **TTS/audio conflicts**. Grounded in code and existing
canonical docs; not a redesign proposal.

**Primary sources:**

| Area | Primary sources |
|------|-----------------|
| Nav / chrome | `webui/server.py` (`NAV_GROUPS`, `SETTINGS_NAV`), `webui/templates/base.html` |
| Settings registry | `webui/settings_registry.py` |
| Lifecycle states | `docs/STATE_MACHINE.md`, `subconscious/state_machine.py`, `guardian/orchestrator.py` |
| Modes / motors | `docs/OPERATIONAL_MODES.md`, `core/motor_groups.py`, `core/motor_lock.py` |
| TTS / audio | `tts/gate.py`, `tts/engines.py`, `tts/audio_sink.py`, `tts/packages.py`, `notifications/{quiet,silent,drainer}.py` |
| Product overview | `README.md` |

---

## 1. Operator UI/UX inventory

### 1.1 Information architecture

The WebUI binds **`0.0.0.0:8082`** (sidecar service or in-process thread). Auth
is tiered (`webui/auth.py`): **public** / **family** / **admin**, modes
`enforce` | `warn` | `off`, with localhost bypass for on-box curl and tests.

**Top-level navigation** uses the header and the Settings sub-navigation.

| Surface | How to open | Intent |
|--------|-------------|--------|
| **Home** | `/` → `/glance` (Operating Mode) | Mode tabs + specifics (default page) |
| **Header** | every page | Simple / Full, notifications, Diary, Settings and e-stop |
| **Settings** | header ⚙ | Core hub + Signals + identity + integrations |

**Settings sub-nav** (`SETTINGS_NAV`) appears only when `page ∈ SETTINGS_SLUGS`:

| Sub-group | Pages |
|-----------|--------|
| Core | Core (`/settings` — multi-domain hub; H2 **Settings — Core**), Signals (`/signals`) |
| Identity & models | Personas, Wake words, Credentials, Backends, **Voice (WIP)**, Prompts |
| Extend & integrations | Tools, Skills, Agents, MCP Bridges, Integrations |

Live pages are constrained by `live_template_policy` (import-time gate): they
must stay “simple” (no heavy settings-only chrome). Settings pages share
`base.html` chrome + the settings sub-nav.

### 1.2 Header and density

The header density button switches between Simple and Full in place. Diary,
notifications, Settings and e-stop stay available in either view.

| Control | Behaviour |
|---------|-----------|
| **Top-bar capture thumbnail** (M94) | Full view; optional Settings toggle. Polls `/guard/latest_capture` ~15 s; links to Guard gallery. Hidden when empty / privacy refusal. |
| **Noise ticker** | Full view; room level from `/ws/state`. |
| **Notification bell** | Badge = `wsState.queue.pending`; click loads `/notify/pending` + ACK. |
| **Settings shortcut** | ⚙ → `/settings`. |
| **Terminate motors (e-stop)** | `POST /control/terminate_motors` — disables motors **immediately**, no sleep animation (`kill_motors` verb). Always one click away. |
| **Live state chips** | Full view where present. Guardian lifecycle, persona, voice engine, quiet mode and last announcement. |
| **Overview strip** | Available on supporting pages in Full. Shows lifecycle, armed wakes, routing and sound layers. Glance uses its own mode status. |

Simple also keeps Home, keyboard shortcut help, the capture thumbnail,
mode descriptions and routes, the detailed Active and Guard cards, Guard
notification settings, Puppet simulation details, expression audio metadata,
and the Settings starter card out of the way. Switch to Full for those
details. Glance's Simple kiosk keeps the camera and mode controls prominent
and omits the detailed status line.

### 1.3 Live pages (purpose + major controls)

#### Operating Mode (`/glance`)
Phone-friendly **mode pad**: Sleep · Active · **Guard** · **Puppet**.

- **Sleep / Active** — POST lifecycle control routes.
- **Guard** — enter/exit, live stream (engaged only), recent capture strip, pan.
- **Puppet** — expression fire/preview + motor direct-actions (reset head, stand,
  simulate wake/text).

State is in the top-bar chips.

#### Overview (persistent chrome, not a tab)
Always-on strip above the tab bar (`_overview_strip.html` via `base.html`):
**routing chips** (configured route, not health), state + persona, armed wakes,
sound layers with deep links to Voice / Animation audio. Answer: “what is this
robot wired to right now?” without leaving the page you’re on.

#### Signals (`/signals` — under Settings → Core group)
Slim **monitoring only**: ambient chip (shows `muted: conv active` when the
conversation owns the mic), auto-quiet history, ambient history chart (window
pills capped at **5 h**), motor primitive line. Opened from Settings sub-nav
(Core → Signals), not a main Live tab. **No 2D HUD** on this page (M92 toggle
under Settings → Display is reserved/dead until product re-attaches it).
Class thresholds are **API-only** (`/ambient_noise/thresholds`).

#### Guard / Motors / Express (retired top-level tabs)
**Guard**, **Motors**, and **Express** are no longer top-nav tabs.

- `/guard` → `/glance?mode=guard` (stream, enter/exit, recent strip, pan).
- `/motors` and `/express` → `/glance?mode=puppet`.
- Guard APIs (`/guard/stream`, `/guard/status`, gallery, pan) and `/motor_locks`
  remain. Guard-on-boot and express-on-detection stay in Settings.

#### Diary (`/diary`)
Activity history (expression/dance log + head-pose curation). **Not** a main
nav tab — open via the topbar **📓** icon. Page has curation summary + recent
log with filter / show-all / load-more.

### 1.4 Configure / Settings pages

#### Core hub (`/settings` — H2 **Settings — Core**)
Registry-driven cards (`GET /config` snapshot) grouped by domain sections
(accordion labels — “Behaviour” is one section among five, not the page scope):

| Section | Keys (representative) |
|---------|------------------------|
| **Audio & voice** | `antenna`, `micro_expr_mood`, `tts_enabled` (WIP master gate), `audio_normalize` |
| **Vision & guard** | `guard_on_boot`, pan interval/angle, express-on-detection (enabled bool only in UI), stand-up-straight, gallery rotate, recent count, panorama mode |
| **Behaviour** | `idle_mode`, `active_mode`, `autosleep`, notify batch/interpret/intro-pool, `boot_announce`, `notify_expression` |
| **Integrations** | `mcp_in_conversation` |
| **Display** | `hud_2d` (**reserved / not wired to Signals**), `topbar_thumb` |

**Bespoke panels** (not pure registry cards):

- **Quiet mode** — timed window; non-critical held; critical drains; spoken only if Announcement TTS on.
- **Night-time volume** — schedule + target %; badge claims “dimmed” only when dim was applied.

#### Personas (`/personas`)
Pick active persona (voice/attitude/role). Active badge; attitude expand;
archived table. Persona switch is a real identity change for the next wake.

#### Wake words (`/wake_words`)
Arm/disarm set, default model, per-word **mode** (chat vs guard action),
thresholds (higher = stricter). Must keep ≥1 armed. Library source shown.

#### Credentials (`/credentials`)
Known integration secrets (admin writes). Filterable status grid; clear
confirm. Includes TTS network / vision LLM keys among others.

#### Backends (`/backends`)
Conversation / analysis LLM model picker, filter, probe/test. Admin for model
writes.

#### Voice (WIP) (`/voice`)
Announcement TTS stack (separate from conversation-agent realtime voice):

- WIP banner + Settings master gate note (**default OFF**).
- Off-device network TTS panel (URL/key/model/voice/instructions; test speak).
- Engine radio (piper / supertonic / espeak / network); optional engines disabled
  in picker when package missing.
- **Optional on-device engines** panel: install / uninstall + disk usage (admin).
- Preview speak; voice list per engine.

#### Prompts (`/prompts`)
Edit system / expression / related prompt files; save / discard / reset to
default; dirty indicators.

#### Tools (`/tools`)
Tools listed **by thread** (conscious / subconscious / etc.) with counts —
visibility into what the model can call.

#### Skills (`/skills`)
Markdown skill playbooks loaded from package; load failures listed; how-to-add
docs.

#### Agents (`/agents`)
Hermes (or similar) background agent status, configure, enable. Long tasks
delegate path for the voice model (M83).

#### MCP Bridges (`/mcp_bridges`)
Enable/disable OpenAPI MCP servers, custom bridge add, prompt addendum, base
launch JSON. Extensibility surface for HA and third-party APIs.

#### Integrations (`/integrations`)
Registered integrations readiness + **Slack** panel (channel, detection post
filter, tokens). Detection feed posting UX.

### 1.5 Live state transport (UX contract)

| Channel | Use |
|---------|-----|
| **WebSocket** `/ws/state` | Top-bar chips, noise, queue pending, guardian state; clients reconnect on drop. |
| **Poll** `GET /state` | Signals tab ambient (~3 s); other cards. |
| **Poll** guard capture | Top-bar thumb ~15 s when enabled. |
| **File control channel** | Sleep/wake/terminate/kill_motors verbs → guardian (not direct motor API from browser for lifecycle). |

Operator mental model: **look live (WS) → act via control verbs / Express /
Guard → tune under Settings**.

---

## 2. Runtime behaviour and sequencing

### 2.1 Process shape (what the operator is talking to)

Three logical threads in one process (`README.md`, folded app / guardian):

1. **Guardian** — lifecycle (sleep/wake/guard), wake-word routing, motor-safety
   orchestration.
2. **Conscious (conversation)** — mic, realtime LLM (e.g. Hugging Face), tools;
   **motor-free guest** after M62 patches.
3. **Subconscious** — sole motor owner when not in guard patrol; drains desires
   queue; announcement TTS; expression LLM ambient desires.

Contract: conscious enqueues **motion desires** (JSONL); subconscious plays
primitives + optional `announce_text`.

### 2.2 Guardian lifecycle states

Six states (`docs/STATE_MACHINE.md`, `subconscious/state_machine.py`):

```
SLEEPING ──wake──► IDLE ──conv start──► LISTENING ⇄ THINKING ⇄ SPEAKING
                      │                      │
                      └──────── MUTED ────────┘
All awake states can → SLEEPING (sleep verb / tool / idle escalation).
SLEEPING has only one exit: IDLE (wake).
```

| State | Operator meaning |
|-------|------------------|
| **SLEEPING** | Motors off / rest; wake-word armed; only wake leaves. |
| **IDLE** | Awake, ready; wake-word armed; subconscious ambient / idle mode. |
| **LISTENING** | Conversation live; user turn (VAD); wake-word **disarmed**. |
| **THINKING** | User finished; model computing. |
| **SPEAKING** | Agent reply audio playing (conversation stack). |
| **MUTED** | Soft silence path without full sleep. |

**Idle mode** (default ON): after ~`t_idle_sleep_s` (300 s) in IDLE without
chat/guard, stay IDLE with calm animations every ~45 s, escalate to real sleep
after ~900 s continuous idle. Wake cancels. Policy:
`behaviours/idle_mode.py` + `guardian/idle_controller.py`.

**Active mode** (default OFF): upward ambient noise breach while IDLE →
synthetic wake (no wake word) + chime; camera presence check; abort if no
person for `presence_grace_s`. `behaviours/active_mode.py` +
`guardian/active_controller.py`.

### 2.3 Control channel (who can change lifecycle)

All lifecycle changes funnel to guardian verbs on a polled file
(`core/live_contracts.py` / `docs/STATE_MACHINE.md` §2):

| Verb | Effect |
|------|--------|
| `sleep` | Stop conv + subconscious, re-arm mic, → SLEEPING |
| `wake` | Leave SLEEPING, re-energize → IDLE |
| `terminate_conv` | Kill conv LLM, re-arm wake-word (no sleep) |
| `kill_motors` | Immediate motor disable — **e-stop**, no animation |
| `simulate_wake` | Synthetic wake (tests / Motors tab) |

Callers: WebUI buttons, `go_to_sleep` tool (M81), wake-word listener.

### 2.4 Conversation turn flow (listen → think → speak)

Happy path (`STATE_MACHINE.md` §3):

1. User utters armed wake-word → `_on_wake_event`.
2. SLEEPING→IDLE→LISTENING; **disarm** wake-word (M59.7).
3. Subconscious up (motors); conv loop starts **in-process**, motor-free
   (M62/M79/M80/M81/M83 seams).
4. Loop: speech → LISTENING→THINKING→SPEAKING→LISTENING; conscious enqueues
   gesture intentions; subconscious renders body + announcement TTS if any.
5. Sleep: tool or verb → stop conv, stop subconscious, **re-arm + detector
   reset (M82)**, → SLEEPING.

**Conversation-agent speech** is the realtime backend’s own audio (e.g. HF
session voice). **Announcement TTS** is a second stack (piper/espeak/network)
used for notifications, greetings, guard lines — see §4.

### 2.5 Operational modes overlay

`docs/OPERATIONAL_MODES.md` + `core/motor_groups.py` modes:

| Mode | Owner thread | Mic | Notes |
|------|--------------|-----|-------|
| **SLEEP** | none | armed | Motors disabled |
| **IDLE** | subconscious | armed | Ambient / idle animations |
| **CHAT** | subconscious | disarmed (VAD) | Full body + conversation |
| **GUARD** | **patrol** | armed* | Subconscious motor-paused |
| **NOTIFICATION** | subconscious | n/a | Overlay on queue; TTS-only under guard |

\* Guard wake-word ignored mid-conversation.

### 2.6 Guard sequencing (UX-relevant)

1. `alexa` (or UI enter) → set `_guard_motor_paused`, start patrol sole motor
   driver.
2. Patrol: pan BASE, level HEAD, detect, track/alert on person; gallery frames.
3. Subconscious desires still drain but **`tts_only`** (speak, no motors).
4. Exit: stop patrol, clear pause only when patrol **confirmed stopped**
   (`_reconcile_guard_patrol_exit`); enter race waits on
   `_subconscious_motor_busy` before first patrol command.

Privacy UX: stream/gallery APIs refuse frames unless guard engaged.

### 2.7 Notification sequencing

1. Ingress: `POST /notify`, MQTT, integrations.
2. Drainer classifies (LLM or rules fallback), may silent-signal low/medium
   (emotion only + pending chat pre-prompt — M21.5).
3. Quiet mode: non-critical accumulate; critical bypasses; on expiry batch
   summary may fire.
4. Desire enqueued: intro gesture + content + announce_text.
5. Under guard → speech only; else gesture + speech (if announcement TTS on).
6. Synth-first for notifications (`REACHY_NOTIF_TTS_FIRST` default on) so audio
   and motion lockstep; announce-wait politeness (see §4).

---

## 3. Motor-conflict mitigations

**Safety property:** at most one thread drives a given motor group at a time.
Two writer threads exist: **subconscious** and **patrol**. (`OPERATIONAL_MODES.md`
§4; `core/motor_groups.py`.)

### 3.1 Motor groups

| Group | Joints / control |
|-------|------------------|
| **BASE** | `body_yaw` (turntable) |
| **HEAD** | pitch/roll/yaw via 4×4 pose |
| **ANTENNA** | left/right |

### 3.2 Single motor owner lock (`core/motor_lock.py`)

Cross-process / cross-thread mutex after historical dual-owner incidents:

- **L2** `fcntl.flock` on motor lock file (default `/tmp/reachy-motor.lock`, env-overridable)
- **L3** optional daemon lock probe
- **L5** heartbeat file (pid/name/freshness)
- **L1** systemd Conflicts= (unit files)
- **L4** single-broker pattern (callers)

`MotorLockHeld` if another owner holds the lock — refuse rather than fight.

### 3.3 Mode → group matrix (canonical)

From `MODE_MOTOR_CONTROL` / OPERATIONAL_MODES §3:

| Mode | Owner | BASE | HEAD | ANTENNA |
|------|-------|------|------|---------|
| SLEEP | — | DISABLED | DISABLED | DISABLED |
| IDLE | subconscious | DRIVES | DRIVES | DRIVES |
| CHAT | subconscious | DRIVES | DRIVES | DRIVES |
| GUARD | patrol | DRIVES | DRIVES | **SUPPRESSED** |
| NOTIFICATION | subconscious | DRIVES† | DRIVES† | DRIVES† |

† Under guard, notification is **TTS-only** (motors suppressed via pause).

### 3.4 Guard motor-pause / TTS-only path

- Enter guard: `orchestrator` sets `_guard_motor_paused = True`.
- Subconscious `execute_desire(..., tts_only=True)` → `_speak_only`: synth +
  play announce; **no** `play_move` / motor_state writes
  (`subconscious/motion_executor.py`).
- Same-owner modes (IDLE/CHAT/NOTIFICATION) serialize on one subconscious
  thread — no cross-thread collision among them.

### 3.5 Enter / exit race handling

| Race | Mitigation |
|------|------------|
| **ENTER** | Patrol waits on `_subconscious_motor_busy` so it does not start while a non-tts_only `play_move` is in flight. |
| **EXIT** | `_reconcile_guard_patrol_exit` clears pause only after patrol thread confirmed stopped; wedged patrol leaves pause TRUE (subconscious stays speech-only) rather than dual-write. |
| **GUARD ⊥ CHAT** | Guard wake ignored in LISTENING/THINKING/SPEAKING/MUTED; sleep exits guard. |
| **Folded conv (M62)** | Conversation loop patched motor-free: MovementManager → bridge, HeadWobbler no-op, shared robot proxy; restored in `finally`. Motion tools stripped (M79); prompt denies body control (M80). |

### 3.6 Operator-facing motor safety controls

- Top-bar **Terminate motors** → `kill_motors` (no animation).
- Sleep path: graceful `goto_sleep` + disable after stopping owners.
- Express / desires never open a second Reachy connection when lock held.

---

## 4. TTS / audio conflict mitigations

### 4.1 Dual voice stacks (the core UX fact)

| Layer | Who speaks | Voice source | Gated by `tts_enabled`? |
|-------|------------|--------------|-------------------------|
| **Conversation-agent speech** | Realtime LLM session | Backend session voice (e.g. HF realtime) | **No** |
| **Announcement TTS** | Subconscious `speak()` / motion announce | piper / supertonic / espeak / network | **Yes** |

Mismatch between these voices is why announcement TTS is **WIP and default
OFF** (`tts/gate.py`, Settings `tts_enabled`, Voice tab banner).

### 4.2 Master announcement gate (WIP)

- File-backed; missing file = **off** (`DEFAULT_ENABLED = False`).
- `speak()` no-ops when off; motion executor strips announce / skips
  `_speak_only`.
- Conversation audio continues unaffected.
- Live re-read per utterance — no restart to flip.

### 4.3 Engines and optional disk cost

- **Always-light:** espeak (fallback), network (OpenAI-compatible `/v1/audio/speech` if configured).
- **Optional heavy:** piper-tts + HF voice models; supertonic + `~/.cache/supertonic`.
- Failover cascade at speak-time: configured engine → available candidates →
  espeak (`tts/engines.py`).
- **Install/uninstall** from Voice tab (admin): `tts/packages.py`,
  `POST /voice/deps/install|uninstall`; wipes model caches; does **not** remove
  shared `onnxruntime`. Extras: `tts-piper`, `tts-supertonic`, `tts`.

### 4.4 Shared speaker ownership (M62)

- Default standalone: `AplayAudioSink` → `plug:reachymini_audio_sink`.
- Folded app: `MediaAudioSink(reachy)` registered so subconscious clips share
  the **same media device** as the conversation loop — avoids two processes
  contending for the speaker (`tts/audio_sink.py`).
- Peak normalize optional (`tts/normalize.py`, default off) at sink choke point.

### 4.5 Quiet / silent / backpressure (notification speech discipline)

| Mechanism | Behaviour | Source |
|-----------|-----------|--------|
| **Quiet mode** | Non-critical held; critical still drains; **spoken** only if Announcement TTS master gate is on; batch on expiry | `notifications/quiet.py`, `tts/gate.py` |
| **Silent signal** | Low/medium: soft emotion, no TTS; text into conv pre-prompt | `notifications/silent.py` |
| **notify_expression OFF** | Speech without gesture | settings registry |
| **Backpressure** | Drainer can hold when overloaded (with quiet) | `notifications/drainer.py` |
| **Announce-wait** | Before spoken desire, wait up to ~`REACHY_ANNOUNCE_WAIT_S` (3 s) while room loud (ambient contract); skip if critical/stale | `motion_executor._wait_for_quiet_before_announce` |
| **Notif synth-first** | `REACHY_NOTIF_TTS_FIRST` default: synth completes before motion so body and audio start together | `motion_executor` |
| **Night volume** | Scheduled quieter ALSA level | Settings night-volume panel / `audio/night_volume.py` |
| **Boot chime** | Non-TTS tone; bypasses announcement gate | `behaviours/boot_chime.py` |
| **Boot announce** | Capability list via TTS — default off | `boot_announce` setting |

### 4.6 Sequencing that reduces self-talk collisions

1. Desire with announce → optional quiet-room wait.
2. Kick synth (or wake-greeting cache hit) in parallel with or before motion
   depending on notif vs normal path.
3. TTS headstart: if motors at rest and synth expected longer than motion,
   delay wake_motors so speech lands with body.
4. Multi-stage animations can stop remaining stages when aplay finishes
   (M20.13) so robot does not keep gesturing after speech ends.
5. Under guard: no motion at all for announce — pure speech path.

### 4.7 Operator UI for audio conflicts

- Settings: **Announcement TTS (WIP)** on/off; normalize; quiet; night volume;
  notify expression; boot announce.
- Voice tab: engine, network, optional package disk management, preview
  (preview also respects master gate).
- Top-bar: quiet chip, last announce, noise class (context for announce-wait).

---

## 5. Cross-cutting UX principles (as implemented)

1. **Split brain:** chat LLM never blocks on motors; body language is
   asynchronous desires (`README.md`).
2. **One motor owner always:** lock + mode matrix + guard pause.
3. **One speaker device when folded:** MediaAudioSink.
4. **Two speech identities until unified:** gate announcement TTS off by default.
5. **Privacy by mode:** camera stream only when guard engaged.
6. **Live re-read settings:** most toggles need no restart.
7. **E-stop always reachable:** top-bar kill motors.
8. **Fail soft on LLM:** notify/expression LLM → rules fallback; health card
   surfaces degradation.

### Known gaps / WIP (current code, not roadmap)

| Item | Status in tree |
|------|----------------|
| Announcement TTS vs conversation voice | **WIP; default OFF** (`tts/gate.py`, Voice tab) |
| On-device neural packages | Optional; install/uninstall UI for disk |
| Superior TTS on battery | Profile flag exists in `behaviours/power.py`; not a full gate like `tts_enabled` |
| Voice tab UX complexity | Marked WIP; engines may mismatch persona realtime voice |

---

## 6. Quick reference — “what happens if…”

| Operator action | Sequencing outcome |
|-----------------|--------------------|
| Say persona wake-word while sleeping | Wake → IDLE → LISTENING; disarm wake-word; greet desire; conv starts |
| Say `alexa` while chatting | Guard wake **ignored** until chat ends |
| Say `alexa` while idle | Enter guard; patrol owns motors; subconscious TTS-only |
| Notification while guarding | Queue drains; speak only (if TTS gate on); no patrol fight |
| Quiet mode + low urgency notify | Held until window ends; may batch |
| Flip Announcement TTS off | Next speak/announce silent; HF conversation speech still works |
| Hit Terminate motors | Immediate disable; no sleep animation |
| Idle 5+ minutes (idle mode on) | Stay IDLE with calm animations; sleep after longer idle |
| Active mode + noise breach | Synthetic wake; presence check; auto-abort if empty room |

---

## 7. Source index (verification map)

| Claim | Source |
|-------|--------|
| Live vs Configure nav | `webui/server.py` `NAV_GROUPS` / `SETTINGS_NAV` |
| Global e-stop / WS chips | `webui/templates/base.html` |
| Settings domains + keys | `webui/settings_registry.py` `SECTIONS` / `REGISTRY` |
| Lifecycle states / M62–M83 | `docs/STATE_MACHINE.md` |
| Mode×motor matrix, exclusivity | `docs/OPERATIONAL_MODES.md`, `core/motor_groups.py` |
| Motor lock layers | `core/motor_lock.py` |
| Guard pause / tts_only | `guardian/orchestrator.py`, `subconscious/motion_executor.py` |
| TTS master gate default off | `tts/gate.py` |
| Dual stack / sink | `tts/audio_sink.py`, `tts/engines.py` |
| Optional packages | `tts/packages.py`, Voice template, `pyproject.toml` extras |
| Quiet / silent notify | `notifications/quiet.py`, `silent.py` |
| Idle / active mode | `OPERATIONAL_MODES.md` §6–8 |

---

*End of report. Generated for current workspace state; behaviour defaults as
coded (notably announcement TTS default OFF / WIP).*
