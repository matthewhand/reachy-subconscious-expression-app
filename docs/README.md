# Reachy Documentation

- [**System Architecture Overview**](ARCHITECTURE.md): Package topology (Mermaid), ownership invariants, and interactive SVG diagram ([`architecture.html`](../reachy_subconscious_expression_app/webui/static/architecture.html), served at `/static/architecture.html`).
- [**Operational Modes & Motor Ownership**](OPERATIONAL_MODES.md): SLEEP, IDLE, CHAT, GUARD, and NOTIFICATION modes with the motor-group exclusivity matrix.
- [**Provider Mode**](PROVIDER_MODE.md): Default onboard local models (Piper, Whisper, HuggingFace) vs. SaaS upgrade (LiteLLM, Breeze TTS).
- [**Processing Scope**](PROCESSING_SCOPE.md): Device / LAN / cloud — one setting for where speech and chat may run.
- [**On-Device Chat LLM**](ON_DEVICE_LLM.md): `llama.cpp` `llama-server` on the robot for On-device mode.
- [**Voice Unification**](VOICE_UNIFICATION.md): Dual voice stack alignment between realtime conversation voice and announcement TTS.
- [**Live NeMo Diarize**](LIVE_DIARIZE.md): Optional env-gated speaker labels (`REACHY_DIARIZE_DISCOVERY_URL`).
- [**Reachy Auto Voice**](AUTO_VOICE.md): Setup, status/errors, and verified daemon package checks.
- [**Pipecat Integration**](pipecat-integration.md): Voice routing, transport, and developer fixtures.
- [**State Machine**](STATE_MACHINE.md): Guardian lifecycle state transitions and safety mitigations.
- [**WebUI Split Parity**](WEBUI_SPLIT_PARITY.md) & [**WebUI Makeover**](WEBUI_MAKEOVER.md): Companion/Workbench surfaces, Glance-first design, kiosk overlays, and 3D kinematics.
- [**Deployment Guide**](DEPLOY.md) & [**Daemon App Status**](DAEMON_APP_STATUS.md): Standalone systemd vs. daemon-managed app registration and rollback.
- [**Technical Debt**](DEBT.md): Tracked architectural debt and mitigation status.
- [**Roadmap**](../ROADMAP.md) & [**Changelog**](../CHANGELOG.md): Open items and release history.

## Operator and Integration References

- [Operator acceptance](UAT_PLAN.md), [viewports](VIEWPORTS.md), and [demo guide](DEMO.md)
- [Lab sandbox](LAB.md) and [UI behaviour report](UI_UX_BEHAVIOUR_REPORT.md)
- [Sleep lock](SLEEP_LOCK.md), [noise wake](NOISE_WAKE.md), and [voice settings](VOICE_SETTINGS.md)
- [Wake pipelines](WAKE_PIPELINES.md), [barge-in](BARGE_IN.md), [mode history](GLANCE_MODE_HISTORY.md), and [Haru backend](haru-backend.md)
- [Ephemeral paths](EPHEMERAL_PATHS.md), [silent E2E 11-stage contract](SILENT_E2E_11_STAGE_SOURCE_ONLY.md), and [evidence contracts](SILENT_E2E_EVIDENCE_CONTRACTS.md)
- [ROS 2 read-only adapter](ROS2_READONLY_ADAPTER.md) and [SDK / ROS 2 compatibility](SDK_ROS2_COMPATIBILITY.md)
- [Rover tools](ROVER_TOOLS.md), [Rover charge interlock](ROVER_CHARGE.md), and [Rover WiFi](ROVER_WIFI.md)
