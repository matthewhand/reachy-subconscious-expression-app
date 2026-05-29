# reachy-subconscious-expression-app

> **Reachy, present.** A Reachy Mini that listens, reacts, and moves on
> its own — its subconscious reads the conversation in real time and
> expresses the mood through its body, so it always feels alive and
> present, not just a talking head.

A drop-in replacement for the stock Reachy Mini conversation app. **Same
mic + speaker + motors + LLM** — but with three key differences that
make conversations feel snappier, richer, and easier to extend.

## What's different vs. the stock conversation app

**1. Conversation feels snappier because motion is offloaded.** The stock
app blocks the chat LLM on every body motion it asks for. We split the
work into two cooperating threads: a *conscious* thread that handles the
realtime conversation, and a *subconscious* thread that owns the motors
and the speaker. The conscious thread fires intentions ("be amused";
"do a dance"; "say this") and *never waits* — the subconscious picks
them up, decides which gesture + voice fits, and renders it in parallel
while the conscious thread keeps talking. Net effect: less awkward
silence after each reply, more natural turn-taking.

**2. The robot has a real personality model, not just a system prompt.**
8 wake-word-summoned personas (Nabu, Lex, Luna, Mycroft, Computer,
Casey, Homie, Boris), each with its own voice, attitude, role, and
signature greeting gesture. Whichever wake-word you say switches to that
persona and it **announces itself in its own voice** ("Nabu here." /
"Boris is awake…"), so you always know who you're talking to. 6 are
armed by default (`alexa` is off by choice; `hey_monster`/Boris is off
because its bundled wake-model is incompatible with the on-device
runtime — still selectable manually). A live mood (valence / arousal /
engagement) decays
toward calm but spikes with events (wake, tool success, milestone done,
user compliment / complaint) and biases which gesture the subconscious
picks. The robot *feels* different in the morning vs. after a busy day.

**3. Extensible without forking.** Plug-in surfaces, all configurable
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

Open `http://<robot-ip>:8082` — you'll land on the Overview tab (live 3D
Reachy + the persona / wake-word map: who wakes from which word, in which
voice). The
[user guide in the docs repo](../reachy-boot/USER_GUIDE.md) walks all
12 tabs with screenshots + common workflows.

## Three threads, one process

```
                     ┌──────────────────┐
                     │  guardian        │  ← sleep/wake lifecycle,
                     │   thread         │     motor-safety mutex
                     └────────┬─────────┘
              ┌───────────────┴───────────────┐
              ▼                               ▼
   ┌──────────────────┐             ┌──────────────────┐
   │  conscious       │             │  subconscious    │
   │   thread         │             │   thread         │
   │                  │             │                  │
   │ • mic            │  desires    │ • motors         │
   │ • realtime LLM   │ ───────────►│ • TTS (4 engines)│
   │ • tool calls     │             │ • expression LLM │
   │ • TTS prompt     │             │ • queue drainer  │
   └──────────────────┘             └──────────────────┘
```

The contract between the two threads is **motion desires** — Pydantic
dicts on a JSON-line queue. The conscious thread enqueues; the
subconscious drains, picks a primitive (one of 101 tagged: 20 dances +
81 emotions), plays it, and TTS-speaks any attached text. A separate
**expression LLM** ambient-emits desires when the conscious is silent.

## What's tested

621 tests total (596 unit + 13 E2E browser tests). The WebUI is real
(open in Chrome and click around). The MCP / Home Assistant / Hermes
paths have been live-verified end-to-end against a real HA at
10.0.0.111 and a real HF LLM.

For status — what's working, what's planned, what's gated — see
[ROADMAP.md in the docs repo](../reachy-boot/ROADMAP.md). For host
modifications (chat-on-boot, motors-on-boot), see
[~/reachy-boot/MODIFICATIONS.md](../reachy-boot/MODIFICATIONS.md).
