title: Reachy Subconscious Expression
emoji: 🌒
colorFrom: indigo
colorTo: purple
sdk: static
pinned: false
short_description: Subconscious body language for Reachy Mini chats
tags: [reachy_mini, reachy_mini_python_app]

# reachy-subconscious-expression-app

**Reachy, present.** A Reachy Mini that listens, reacts, and moves on its own —
its subconscious reads conversation and expresses mood through body, so it feels
always alive, not just a talking head.

*Drop-in replacement for the stock Reachy Mini app. Same mic + speaker + motors +
LLM, but with key differences:*

1. **Snappier conversation.** Motion offloaded to a subconscious thread; conscious
   thread never blocks on body gestures. Less awkward silence, more natural turn-taking.
   Mood decays toward calm; fills quiet gaps with micro-expressions; slips into idle
   after ~15 min quiet.

2. **Persona + tools.** 8 wake-word-summoned personas (Nabu, Lex, Luna, Mycroft,
   Computer, Casey, Homie, Boris). Each announces itself in its own voice.
   6 armed by default. Real mood (valence/arousal/engagement) biases gesture picks.

3. **Stand watch.** `alexa` toggles guard mode: on-device tiered CV (Haar → YOLO)
   looking for people/animals. Random intruder alert + startled emotion + head-tracking
   lock-on. Auto-back-off; guard-on-boot option. If camera stalls, re-acquires feed
   itself. No live video unless guard engaged.

4. **Extensible.** WebUI port 8082 plug-in surfaces:
   - MCP bridges (drop any OpenAPI service; LLM gets tools automatically)
   - Skills (markdown playbooks under `skills/<name>.md`)
   - Async agents (Hermes: external API, SSE progress, result injects or queues)
   - Event ingress (POST /notify, MQTT; configure via env)

**Quick start (WebUI, no motors — safe to run anytime):**

```bash
venv/bin/python -m uvicorn reachy_subconscious_expression_app.webui.server:app \
  --host 0.0.0.0 --port 8082
```

Open `http://<ip>:8082` — lands on **Glance** (`/glance`): Operating Mode pad
(Sleep / Active / Guard / Puppet). Glance-first. Deeper knobs under **Settings — Core**.

**Demo mode** (hardware-free WebUI preview):

```bash
python -m reachy_subconscious_expression_app.webui --demo --port 0
```

See docs/DEMO.md for full details.

**Two deploy modes:**
- **Standalone/dedicated:** systemd runs `folded_app` + WebUI sidecar.
- **Daemon-managed (M63):** daemon discovers app via `reachy_mini_apps` entry point,
  launches `python -u -m reachy_subconscious_expression_app.main`, injects robot
  connection into `run(reachy_mini, stop_event)`. App takes shared file motor lock
  before SDK connection. Run one mode at a time. See docs/DAEMON_APP_STATUS.md.

**Role diagram:** guardian (lifecycle + motor-safety mutex) → conscious (mic, LLM,
tools, TTS) + subconscious (motors, TTS 4 engines, expression LLM, queue drainer).
Contract: JSON-line "motion desires" queue.

**What's tested:** unit, WebUI and browser checks. DEVELOPER.md for test setup.
UAT_PLAN.md for live acceptance.

For full architecture diagram: docs/ARCHITECTURE.html (or /static/architecture.html
in the WebUI).