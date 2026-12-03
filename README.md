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

## Try the WebUI

From the root of this checkout, use Python 3.12 or newer. The demo simulates the robot and listens on this computer's loopback interface.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install .
python -m reachy_subconscious_expression_app.webui --demo
```

Open [Glance](http://127.0.0.1:8082/glance). Try Sleep, Statue, Animated, Chat or Guard. Puppet opens an overlay. Stop the preview with Ctrl+C. The [demo guide](docs/DEMO.md) describes which controls are simulated.

## Running on a Reachy Mini

Choose one motor owner. In standalone mode, systemd runs the folded app and a WebUI sidecar. In daemon-managed mode, the daemon discovers the installed app through the `reachy_mini_apps` entry point and supplies the robot connection. See [daemon registration and rollback](docs/DAEMON_APP_STATUS.md) before changing launch modes.

For Pipecat setup, the error/status guide and the verified 0.0.3 wheel, see [Reachy Auto voice](docs/AUTO_VOICE.md).

The guardian manages lifecycle and motor ownership. The conversation thread handles speech and tools, and the expression thread consumes queued motion requests. See the [architecture diagram](docs/ARCHITECTURE.html).

See [release status](STATUS.md) for outstanding acceptance gates, the [developer guide](DEVELOPER.md) for offline checks, and the [UAT plan](docs/UAT_PLAN.md) for supervised hardware acceptance.

## What's tested

- **Unit** (`tests/unit`): core, conversation, guardian, wake-word, webui, scripts.
- **WebUI** (`tests/webui`): route, slug, settings, and viewport/touch contracts.
- **Browser** (`tests/webui`, Playwright/Chromium): viewport matrix + phone touch.
- Offline only: no robot motion/audio/mic; hardware acceptance is owner-only.

## Roadmap TODO

Hand off any item below to a less-experienced agent: each has a private-repo
GitHub issue with Intent / Success / Constraints / Owner and step-by-step handoff
notes. Full detail lives in [ROADMAP.md](ROADMAP.md).

**Now**

- [ ] #298 — Verify Glance/Settings across the viewport matrix (Playwright, per-viewport console/overflow/E-STOP/44px).
- [ ] #299 — Confirm a live conversation reaches `session.update` and `/transcript` (resolve LiteLLM 401).
- [ ] #300 — Expand the Playwright capture matrix beyond one PNG per tab.
- [ ] #301 — Consolidate agent-tool delegation (D3) after real `agent-tool-usage.json` counts.
- [ ] #296 — Provide wake-word assets for a fresh daemon install (0.0.3 wheel ships zero models) + offline packaging check.
- [ ] #312 — Remove the Voice WIP banner once Phase 3 parity criteria are met.

**Next**

- [ ] #302 — Wire a non-LLM sleep/stop voice path (no transcript keyword matching).
- [ ] #303 — Decide the 2D HUD: remove the dead toggle or re-attach the schematic to Signals.
- [ ] #304 — M65 HA Assist real pipeline for `ha_assist` (if still desired).
- [ ] #310 — Decide / re-implement the secondary active-mode persona (D5).
- [ ] #308 — P3 polish + #46 leftover (ambient Y-scale, 44px sleep-wake, Integrations naming, idle mtime gate).

**Later**

- [ ] #309 — Daemon 50 Hz rate knob (upstream-blocked).
- [ ] #305 — #41 guardian-state cross-process merge-under-flock.
- [ ] #315 — #36 `/voice/deps` 202 job + progress endpoint.
- [ ] #306 — #36 camera MJPEG generator off the sync loop.
- [ ] #314 — #38 Copilot guard-hours live endpoint (product decision).
- [ ] #307 — #43 per-label confidence floor; drop Haar from the patrol decision.
- [ ] #311 — Hermes webhook/SSE if Hermes adds push (D4).
- [ ] #313 — Full USER_GUIDE prose rewrite.
