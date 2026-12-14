# ROADMAP

Tracked remaining work for `reachy-subconscious-expression-app`. Completed milestones are recorded in [CHANGELOG.md](CHANGELOG.md).

## Open Items

### Core & Voice
1. **Live conversation end-to-end confirmation** — Verify a real session reaches `session.update` and populates `/transcript` cleanly under live provider auth (#299).
2. **Consolidate agent-tool delegation (D3)** — Consolidate `delegate_to_agent` (blocking) and `submit_agent_task` (async notify) once real `agent-tool-usage.json` counts are collected (#301).
3. **Voice Phase 3 parity** — Remove the Voice WIP banner once chat/announcement voice parity criteria in [`docs/VOICE_UNIFICATION.md`](docs/VOICE_UNIFICATION.md) are met (#312).

### Hardware-Gated Acceptance (Owner-Only)
4. **11-stage silent hardware E2E acceptance** — Run three consecutive complete 11-stage safety runs on physical hardware (#234).
5. **Daemon app registry & HA dashboard card** — Reconcile daemon discovery status and HA dashboard card verification on target hardware (#232).

### Upstream / External Dependencies
6. **Daemon 50 Hz control-loop rate knob** — Wire if upstream `reachy_mini` exposes a supported rate knob (#309).
7. **Hermes push notifications (D4)** — Replace the 15 s Hermes poll loop with webhook/SSE if Hermes adds push callbacks (#311).
