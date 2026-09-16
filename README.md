---
title: Reachy Subconscious Expression
emoji: 🌒
colorFrom: indigo
colorTo: purple
sdk: static
pinned: false
short_description: Subconscious body language for Reachy Mini chats
tags:
 - reachy_mini
 - reachy_mini_python_app
---

# reachy-subconscious-expression-app

> **Reachy, present.** A Reachy Mini that listens, reacts, and moves on
> its own — its subconscious reads the conversation in real time and
> expresses the mood through its body, so it always feels alive and
> present, not just a talking head.

A drop-in replacement for the stock Reachy Mini conversation app. **Same
mic + speaker + motors + LLM** — but with a handful of key differences
that make conversations feel snappier and richer, let the robot stand
watch, and keep it easy to extend.

## Operator UI

Glance is the kiosk home: camera, **Sleep / Statue / Animated / Guard**,
and pad toggles (Chat, SFX, Wake, Object Detection, Webcam). Phone
swipes Cam → Modes → Audio instead of always-open side panes. Phone is
the baseline (big tiles, fewer options); tablet then desktop add chrome —
see [`docs/VIEWPORTS.md`](docs/VIEWPORTS.md).

![Glance](docs/ui/glance.png)

**Modes** — Sleep, Statue, Animated, Guard. Chat is a pad toggle, not a mode.

![Modes](docs/ui/modes.gif)

**Pad toggles** — off = strike + colour; the label stays (Wake, not “Wake off”).

![Toggles](docs/ui/toggles.gif)

**Phone** — Cam → Modes → Audio. Wordmark stays “Reachy”.

![Phone](docs/ui/phone-swipe.gif)

**Puppet** — left pane is emotions / dances / Fire / Preview (SFX is the pad toggle).

![Puppet](docs/ui/puppet.gif)

**Wake words** — armed set, personas, routing. Status is On / Off / broken / stop.

![Wake words](docs/ui/wake_words.png)

**Settings** (core audio) and **Signals** (ambient + motor):

![Settings](docs/ui/settings.png)
![Signals](docs/ui/signals.png)

**Operator home is `/glance`**. Simple density is the kiosk default. There is
no Overview tab and no 12 Live tabs. `POST /look_at {"query":"…"}` is a
one-shot “look at that” (not Guard lock-on). Live branch is **`master`**.
Conversation backend is **local** (Whisper + LiteLLM + streaming Breeze TTS);
Hugging Face realtime is still available via `CONVERSATION_BACKEND`. See
[`STATUS.md`](STATUS.md). Experimental operator surfaces live under `/lab`
(Deck, Rhythm, Mood Pad, Copilot — flask icon in the topbar). Rhythm already
graduated to `/schedule` (calendar icon); Deck / Mood Pad / Copilot are
**partially** live-wired (some controls still simulated). How a lab page becomes core UI:
[`docs/LAB.md`](docs/LAB.md). WebUI is **HTTP `:8082` and HTTPS `:8083`**
(self-signed cert under `~/.config/reachy/webui-tls/`). Use HTTPS from
another machine if you need the **browser** microphone; talking to Reachy
still uses the robot's own mic on either scheme. `:8443` is the Reachy Mini
daemon — do not steal it. Disable TLS with `WEBUI_TLS_PORT=0`. The topbar
**Private** toggle is on-device inference vs network services off this robot
(LAN or cloud).

## What's different vs. the stock conversation app

**1. Conversation feels snappier because motion is offloaded.** The stock
app blocks the chat LLM on every body motion it asks for. We split the
work into two cooperating threads: a *conscious* thread that handles the
realtime conversation, and a *subconscious* thread that owns the motors
and the speaker. The conscious thread fires intentions ("be amused";
"do a dance"; "say this") and *never waits* — the subconscious picks
them up, decides which gesture + voice fits, and renders it in parallel
while the conscious thread keeps talking. Net effect: less awkward
silence after each reply, more natural turn-taking. The conversation
model also has session tools beyond gesture + speech: it can **look
through the webcam** (grabs a frame off the one shared camera connection
and sees it as an image), **go quiet** on request, **put itself to
sleep**, **delegate a long task to a background agent**, and **upgrade
onboard LLM/TTS to network SaaS** (`provider_mode`; default is local
piper + huggingface — see [`docs/PROVIDER_MODE.md`](docs/PROVIDER_MODE.md)
for upgrade/downgrade). These tools
install for the duration of a session and are removed cleanly when it
ends.

**2. The robot has a real personality model, not just a system prompt.**
8 wake-word-summoned personas (Nabu, Lex, Luna, Mycroft, Computer,
Casey, Homie, Boris), each with its own voice, attitude, role, and
signature greeting gesture. Whichever wake-word you say switches to that
persona and it **announces itself in its own voice** ("Nabu here." /
"Boris is awake…"), so you always know who you're talking to. 6 are
armed by default (`alexa` doesn't summon a persona — it's an action
wake-word that toggles guard mode, below; `hey_monster`/Boris is off
because its bundled wake-model is incompatible with the on-device
runtime — still selectable manually). A live mood (valence / arousal /
engagement) decays
toward calm but spikes with events (wake, tool success, milestone done,
user compliment / complaint) and biases which gesture the subconscious
picks. The robot *feels* different in the morning vs. after a busy day.
It also stays subtly alive *between* turns: while a conversation is live
but quiet, a small "I'm listening" micro-expression (a tilt, a nod, a
glance) fills the gaps roughly every ten seconds. And when a conversation
fully lulls, instead of sitting awake forever it slips into **idle mode** —
keeping an ear open (wake-word armed) while playing a calm "still alive"
animation now and then, and only resting its motors after about fifteen
minutes; a wake-word picks the conversation right back up. And it isn't easily
false-woken — after you tell it to go to sleep, the wake-word goes deaf
for a few seconds and then stays least-sensitive for about an hour before
ramping back to normal over the day, so the TV or background chatter
doesn't keep bouncing it awake; a genuine wake resets the curve. Going to
sleep also fades the speaker volume to silence over a few seconds (a real
wake-word restores it *before* the greeting), and the conversation model
can mute on request.

**3. It can stand watch.** Say `alexa` and the robot toggles into a
watchful **guard mode**: a single patrol thread takes sole control of the
motors and runs a slow eye-level sweep of the room, settling for a couple
of seconds at each spot to capture a frame and run **on-device tiered
computer vision** (a fast Haar pass, then YOLO) looking for people and
animals. Spot a person or a face and it sounds a **randomly-varied intruder
alert** (*"Intruder detected. Red alert."* …), throws a **startled emotion**,
and **locks on — head-tracking the intruder instead of panning** — standing
down only after a few minutes with no one there, when it says *"all clear,
returning to patrol"* and resumes the sweep. (Frequent false-positive labels
like *cat* are blacklisted, so they never trip the alarm.) See nothing and it
relaxes — the delay
between moves doubles each time, all the way down to a once-a-day idle so a
quiet room costs almost nothing (or set **guard-on-boot**, which keeps it
sweeping continuously so it's a real sentry while you're away). Say `alexa`
again to stand down. It announces entering and leaving the watch in its
base voice, and the subconscious antenna-idle politely stands aside so the
patrol stays the only thing driving the motors. Built for an unattended
trip: if the camera ever stalls to black frames it **re-acquires the feed
itself**, and the live view is **refreshed continuously** between pans so
watching from afar stays smooth. **Privacy is gated by design:** the
WebUI's live guard camera stream (Glance → Guard on the mode pad — not a
separate Live tab) returns *nothing* — HTTP 403, re-checked on every
single frame — unless guard mode is actually engaged. No watch, no video.
Recent captures sit on that same Guard panel; the full gallery lives
under Settings.

**4. Extensible without forking.** Plug-in surfaces, all configurable
from the WebUI on port 8082:
   - **MCP bridges**: drop any OpenAPI-described service in (Home
     Assistant, Slack, your own); the LLM gets tools for it
     automatically. Bundled bridges for HA + 13 popular APIs.
   - **Skills**: markdown playbooks with YAML frontmatter under
     `skills/<name>.md` — the LLM reads + follows them inline
     (Claude-Code-style). Bundled examples: announce_milestone,
     handoff_to_persona.
   - **Async agents (Hermes)**: long-running AI tasks fire to an
     external Hermes API server, stream progress over SSE, and the
     result either injects into the live conversation or queues as a
     notification when the robot's next idle.
   - **Event ingress channels**: external systems push notifications in
     via (a) `POST /notify` (HTTP, HA-shaped), (b) MQTT — either as
     **queue backend** (set `MQTT_HOST` and the queue itself swaps to
     MQTT-backed storage) or as a **generic event-bus subscriber**
     (M20.14, planned) where a background thread maps MQTT topics →
     `NotificationRequest` via pluggable adapters. Home Assistant is
     the canonical example adapter; the same pipeline serves
     Zigbee2MQTT, openHAB, Tasmota, energy monitors, octoprint, or any
     custom shop-floor sensor that speaks MQTT.

## Quick start

```bash
# WebUI (no motors — safe to run anytime)
/venvs/apps_venv/bin/python -m uvicorn \
    reachy_subconscious_expression_app.webui.server:app \
    --host 0.0.0.0 --port 8082
```

Open `http://<robot-ip>:8082` — you'll land on **Glance** (`/glance`): the
Operating Mode pad (**Sleep / Active / Guard / Puppet**). The WebUI is
glance-first. Deeper knobs live under **Settings — Core**. **Signals** is
monitoring-only (ambient, auto-quiet history, motor line — the 2D HUD is
not rendered). The
[user guide in the docs repo](../reachy-boot/USER_GUIDE.md) is glance-first
(banner + screenshot sweep) and walks common workflows.

## Two deploy modes

* **Standalone / dedicated mode** (documented dev + fallback path): systemd
  runs `python -m reachy_subconscious_expression_app.folded_app` (which opens
  its own `ReachyMini` under the file motor-lock) plus the sidecar WebUI unit
  — see `systemd/`.
* **Daemon-managed mode (M63)**: the Reachy Mini daemon discovers
  `ReachySubconsciousExpressionApp` via the `reachy_mini_apps` entry point,
  launches `python -u -m reachy_subconscious_expression_app.main`, and injects
  the single robot connection into `run(reachy_mini, stop_event)`. The app
  never opens its own connection in this mode; the WebUI runs as an in-process
  thread and is advertised to the daemon dashboard via `custom_app_url`
  (port 8082). The file motor-lock is still taken as the cross-mode mutex, so
  a still-enabled standalone deployment makes the daemon-managed app refuse
  cleanly instead of fighting for the motors. Run one mode at a time.

## Role diagram (guardian / conscious / subconscious)

This is a *role* diagram, not a thread census. The folded guardian process
is the main thread plus ~10 helpers (wake-listener, inactivity, patrol,
supervisor, …). Standalone deploy is two processes (folded app + WebUI sidecar).

```mermaid
flowchart TB
    G["<b>guardian</b> thread<br/>sleep/wake lifecycle · motor-safety mutex"]
    G --> Con & Sub
    Con["<b>conscious</b> thread<br/>• mic<br/>• realtime LLM<br/>• tool calls<br/>• TTS prompt"]
    Sub["<b>subconscious</b> thread<br/>• motors<br/>• TTS (4 engines)<br/>• expression LLM<br/>• queue drainer"]
    Con -- "desires (JSON-line queue)" --> Sub
```

The contract between the two threads is **motion desires** — Pydantic
dicts on a JSON-line queue. The conscious thread enqueues; the
subconscious drains, picks a primitive (one of 101 tagged: 20 dances +
81 emotions), plays it, and TTS-speaks any attached text. A separate
**expression LLM** fires when conversation is *engaged and producing new
transcript words* (word threshold + throttle). Silence gaps are filled by
the separate `MicroExpressionEmitter`, not the expression LLM.

For the full interactive visual architecture diagram covering all threads,
audio paths, vision pipelines, hardware actuators, and motor exclusivity rules,
see [docs/ARCHITECTURE.html](docs/ARCHITECTURE.html) (or view live in the WebUI
at [`/static/architecture.html`](http://10.0.0.39:8082/static/architecture.html)).

## What's tested

~3,798 tests collected at `f2c9f88` (unit + contract + 36 E2E browser tests).
Green is an **on-device** claim; a fresh off-robot venv is not hermetic
(vendor conv tree, wakeword ONNX, cv2, meshes). The WebUI is real
(open in Chrome and click around). The MCP / Home Assistant / Hermes
paths have been live-verified end-to-end against a real HA at
10.0.0.111. HF router / LiteLLM classify need the on-device tokens.

For the **system architecture** (complete SVG topology of guardian, conscious,
subconscious, and guard patrol threads, dual audio stacks, tools, and hardware
actuators), see [docs/ARCHITECTURE.html](docs/ARCHITECTURE.html).

For the **lifecycle state machine** (sleep ↔ awake ↔ conversation), the
sleep/wake control channel, and the mitigations that let the folded conv
loop share the motors safely (M62 / M79 / M80 / M81 / M82), see
[docs/STATE_MACHINE.md](docs/STATE_MACHINE.md).

For the **operational modes** (Chat / Guard / Notification / Sleep), the
motor groups (base / head / antenna) each one drives, and the exclusivity
rules that stop two threads commanding the same motor, see
[docs/OPERATIONAL_MODES.md](docs/OPERATIONAL_MODES.md) (model +
per-mode sequence diagrams; data lives in `motor_groups.py`). The WebUI
**Diary** (topbar history — not a Live tab) logs every expression/dance
played with the head pose afterwards, so you can curate which moves leave
the head facing down.

For status — what's working, what's planned, what's gated — see
[ROADMAP.md in the docs repo](../reachy-boot/ROADMAP.md). For host
modifications (chat-on-boot, motors-on-boot), see
[~/reachy-boot/MODIFICATIONS.md](../reachy-boot/MODIFICATIONS.md).
