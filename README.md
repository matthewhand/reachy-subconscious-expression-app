---
title: Reachy Subconscious Expression
emoji: 🌒
colorFrom: indigo
colorTo: purple
sdk: static
pinned: false
short_description: Subconscious body language for Reachy Mini chats
tags: [reachy_mini, reachy_mini_python_app]
---

# reachy-subconscious-expression-app

## Purpose

**Reachy, present.** A Reachy Mini that listens, reacts, and moves on its own —
its subconscious reads conversation and expresses mood through body, so it feels
always alive, not just a talking head.

*Drop-in replacement for the stock Reachy Mini app. Same mic + speaker + motors +
LLM, with separated lifecycle, expression, and conversation ownership:*

1. **Snappier conversation.** Motion offloaded to a subconscious thread; conscious
   thread never blocks on body gestures. Mood decays toward calm, fills quiet gaps
   with micro-expressions, and slips into idle after configurable inactivity.
2. **Separated voice worker & personas.** 8 wake-word-summoned personas (Nabu, Lex,
   Luna, Mycroft, Computer, Casey, Homie, Boris) plus an isolated voice worker
   process (`Haru` primary, optional `GPT-Live` fallback) and `device` / `lan` /
   `cloud` processing scopes.
3. **Stand watch & wave-to-chat.** `alexa` toggles guard mode: on-device tiered CV
   (`Haar → YOLO`) looking for people/animals, alert announce, head-tracking
   lock-on, and privacy-gated camera streaming. `statue` boot listens for waves or
   wake words without auto-starting chat.
4. **Split WebUI & extensibility.** Companion and Workbench WebUI (port 8082) with:
   - MCP bridges & stdio MCP server (`reachy_subconscious_expression_app.mcp_server`)
   - Skills (`reachy_subconscious_expression_app/skills/*.md`)
   - Async agents (Hermes SSE) & event ingress (`POST /notify`, MQTT)
   - Guarded 6WD Rover tools with chassis charge interlock (`[rover]` extra)

## Try the WebUI

From the root of this checkout, use Python 3.12 or newer. The demo simulates the
robot and listens on this computer's loopback interface.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install .
python -m reachy_subconscious_expression_app.webui --demo
```

Open [Glance](http://127.0.0.1:8082/glance). Try Sleep, Statue, Animated, Chat or
Guard. Stop the preview with `Ctrl+C`. See the [demo guide](docs/DEMO.md) for
which controls are simulated.

## Running on a Reachy Mini

Choose one motor owner. In standalone mode, systemd runs the folded app and a
WebUI sidecar. In daemon-managed mode, the daemon discovers the installed app
through the `reachy_mini_apps` entry point and supplies the robot connection.
See [daemon registration and rollback](docs/DAEMON_APP_STATUS.md) before
changing launch modes.

For Pipecat setup, the error/status guide, and verified wheel packaging, see
[Reachy Auto voice](docs/AUTO_VOICE.md).

The guardian manages lifecycle and motor ownership (`guardian/orchestrator.py`
and its domain mixins), the conversation layer handles speech and tools, and the
subconscious expression thread consumes queued motion requests. See the
[architecture guide](docs/ARCHITECTURE.md) and the interactive diagram at
`/static/architecture.html`.

Root `index.html` and `style.css` provide the static Hugging Face Space
storefront page; runtime templates live under `reachy_subconscious_expression_app/webui/templates/`.

See [release status](STATUS.md) for current acceptance gates,
[changelog](CHANGELOG.md) for recent changes, the
[developer guide](DEVELOPER.md) and [contributing guide](CONTRIBUTING.md) for
offline checks, [security policy](SECURITY.md) for safety/auth details, and the
[UAT plan](docs/UAT_PLAN.md) for supervised hardware acceptance. Licensed under
[Apache-2.0](LICENSE).

## What's tested

- **Unit** (`tests/unit`): core, guardian/motor handoffs, conversation, wake-word,
  webui, privacy/hygiene (`test_no_private_ip_literals.py`), wheel packaging.
- **Voice split** (`tests/voice_split`): Haru/GPT-Live routing, worker shutdown,
  and allowlisted subprocess environment.
- **WebUI & Browser** (`tests/webui`, Playwright/Chromium): route, slug,
  settings, Companion/Workbench parity, viewport matrix (`320x537` to
  `2560x1080`), and phone touch targets.
- Offline only: no robot motion/audio/mic; hardware acceptance is owner-only.

## Roadmap TODO

Tracked open work (details and acceptance criteria live in [ROADMAP.md](ROADMAP.md)):

- [ ] #299 — Confirm a live conversation session (`session.update` and `/transcript`).
- [ ] #301 — Consolidate agent-tool delegation (`delegate_to_agent` vs `submit_agent_task`) from live usage counts.
- [ ] #312 — Remove the Voice WIP banner once Phase 3 chat/announce parity criteria are met.
- [ ] #234 — Complete all 11 supervised hardware E2E safety stages on physical hardware.
- [ ] #232 — Reconcile Reachy daemon app registry and HA dashboard card status on target hardware.
- [ ] #309 — Revisit daemon 50 Hz control-loop rate knob (upstream-blocked).
- [ ] #311 — Replace 15 s Hermes polling with webhook/SSE if Hermes adds push.
