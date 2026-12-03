# Reachy Documentation

- [**System Architecture Diagram (Interactive SVG)**](ARCHITECTURE.html): Complete system topology including guardian lifecycle, conscious cognition, subconscious motion, guard vision, dual voice stacks, and hardware actuators. Live WebUI view: [`/static/architecture.html`](/static/architecture.html).
- [**Operational Modes & Motor Ownership**](OPERATIONAL_MODES.md): SLEEP, IDLE, CHAT, GUARD, and NOTIFICATION modes with the motor-group exclusivity matrix.
- [**Provider Mode**](PROVIDER_MODE.md): Default onboard local models (Piper, Whisper, HuggingFace) vs. SaaS upgrade (LiteLLM, Breeze TTS).
- [**Processing scope**](PROCESSING_SCOPE.md): Device / LAN / cloud — one setting for where speech and chat may run. Default LAN via the LiteLLM proxy.
- [**On-device chat LLM**](ON_DEVICE_LLM.md): llama.cpp `llama-server` on the robot for On-device mode.
- [**Voice Unification**](VOICE_UNIFICATION.md): Dual voice stack alignment between realtime conversation voice and announcement TTS.
- [**Live NeMo diarize**](LIVE_DIARIZE.md): Optional env-gated speaker labels (`REACHY_DIARIZE_DISCOVERY_URL`); moss STT still owns the turn.
- [**Reachy Auto voice**](AUTO_VOICE.md): Setup, status and errors, and the verified daemon package.
- [**Pipecat integration**](pipecat-integration.md): Voice routing, transport and developer fixtures.
- [**State Machine**](STATE_MACHINE.md): Guardian lifecycle state transitions and safety mitigations.
- [**WebUI Makeover**](WEBUI_MAKEOVER.md): Glance-first WebUI design, kiosk overlays, and 3D kinematics.
- [**Deployment Guide**](DEPLOY.md): Standalone systemd vs. daemon-managed M63 app.
- [**Technical Debt**](DEBT.md): Tracked architectural debt and mitigation status.
- [**Roadmap**](../ROADMAP.md): Now / Next / Later, each item linked to a private-repo issue. Handoff summary in the [README Roadmap TODO](../README.md#roadmap-todo).

## Operator and integration references

- [Operator acceptance](UAT_PLAN.md), [viewports](VIEWPORTS.md) and [demo](DEMO.md)
- [Lab](LAB.md) and [UI behaviour](UI_UX_BEHAVIOUR_REPORT.md)
- [Sleep lock](SLEEP_LOCK.md), [noise wake](NOISE_WAKE.md) and [voice settings](VOICE_SETTINGS.md)
- [Wake pipelines](WAKE_PIPELINES.md), [barge-in](BARGE_IN.md) and [ROS 2 adapter](ROS2_READONLY_ADAPTER.md)
- [Ephemeral paths](EPHEMERAL_PATHS.md) and [documentation audit](REVIEW_2026-09-29.md)
- [Git reconciliation register (#227)](GIT_RECONCILIATION_REGISTER_227.md): read-only branch/stash/worktree register template and refresh procedure
- [Outage preservation runbook (#239)](OUTAGE_PRESERVATION_RUNBOOK_239.md): encrypted off-host destination, checksum and restore procedure
- [Restricted artifact classification (#239)](RESTRICTED_ARTIFACT_CLASSIFICATION_239.md): categories that must never reach a source repo
- [Rover tools and motion gate](ROVER_TOOLS.md): voice/chat model tools for the 6WD base
