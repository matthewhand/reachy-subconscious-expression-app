# Reachy Documentation

- [**System Architecture Diagram (Interactive SVG)**](ARCHITECTURE.html): Complete system topology including guardian lifecycle, conscious cognition, subconscious motion, guard vision, dual voice stacks, and hardware actuators. Live WebUI view: [`/static/architecture.html`](/static/architecture.html).
- [**Operational Modes & Motor Ownership**](OPERATIONAL_MODES.md): SLEEP, IDLE, CHAT, GUARD, and NOTIFICATION modes with the motor-group exclusivity matrix.
- [**Provider Mode**](PROVIDER_MODE.md): Default onboard local models (Piper, Whisper, HuggingFace) vs. SaaS upgrade (LiteLLM, Breeze TTS).
- [**Processing scope**](PROCESSING_SCOPE.md): Device / LAN / cloud — one setting for where speech and chat may run. Default LAN via the LiteLLM proxy.
- [**On-device chat LLM**](ON_DEVICE_LLM.md): llama.cpp `llama-server` on the robot for On-device mode.
- [**Voice Unification**](VOICE_UNIFICATION.md): Dual voice stack alignment between realtime conversation voice and announcement TTS.
- [**Live NeMo diarize**](LIVE_DIARIZE.md): Optional env-gated speaker labels (`REACHY_DIARIZE_DISCOVERY_URL`); moss STT still owns the turn.
- [**Pipecat voice modes**](pipecat-integration.md): `voice_mode` local / pipecat_fast (SmallWebRTC) / diarize (MOSS batch or NeMo). Off by default.
- [**State Machine**](STATE_MACHINE.md): Guardian lifecycle state transitions and safety mitigations.
- [**WebUI Makeover**](WEBUI_MAKEOVER.md): Glance-first WebUI design, kiosk overlays, and 3D kinematics.
- [**Deployment Guide**](DEPLOY.md): Standalone systemd vs. daemon-managed M63 app.
- [**Technical Debt**](DEBT.md): Tracked architectural debt and mitigation status.
