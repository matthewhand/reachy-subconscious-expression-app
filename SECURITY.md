# Security Policy

## Reporting a Vulnerability

Please report security vulnerabilities privately rather than opening a public issue:
- Use GitHub Security Advisories ("Report a vulnerability") on this repository, or contact the maintainer (`@matthewhand`) directly.
- Include reproduction steps, affected component/version, and potential impact. Do not include live credentials, private LAN addresses, or household media.

## Safety & Privacy Model

This project controls physical robot actuators, audio hardware, and an optional rover base alongside a FastAPI WebUI:

1. **Single Motor Owner:** Hardware motion is serialized through the guardian/subconscious motor lock (`core/motor_lock.py`) and daemon ownership checks.
2. **Operator E-STOP & Sleep Lock:** `kill_motors` latches torque off persistently across restarts until an explicit `enable_motors` command is issued; `sleep_lock` suppresses wake-word and wave triggers.
3. **WebUI Authentication (`REACHY_AUTH_MODE=enforce`):** Mutating endpoints, `/state`, `/transcript`, settings, and WebSockets require Bearer/session authentication when enforcement is enabled. Binding to non-loopback addresses with enforcement active refuses to start without a configured token.
4. **Camera & Audio Privacy:** Live camera streams are gated off unless Guard mode (or explicit one-shot `look_at` capture) is active. Subprocess voice workers receive an explicit allowlisted environment (`guardian/voice_process.py`) rather than inheriting parent credentials.
5. **Processing Scope:** `device`, `lan`, and `cloud` scopes (`core/processing_scope.py`) fail closed when required local/LAN endpoints are absent, preventing silent fallback to cloud providers.
6. **Repository Hygiene:** Automated offline tests (`tests/unit/core/test_no_private_ip_literals.py`) block RFC1918 IP literals, mDNS hostnames, and device home paths from being committed.
