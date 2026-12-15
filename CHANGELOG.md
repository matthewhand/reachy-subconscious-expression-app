# Changelog

All notable changes to `reachy-subconscious-expression-app` are recorded here.

## v0.0.3 — 2026-12-15

- **Release & CI Publication Readiness (#488 / #489):**
  - Restored canonical SPDX Apache-2.0 text in `LICENSE`, set `asyncio_default_fixture_loop_scope = "function"` in `pyproject.toml`, aligned router counts (`31` modules) across architecture docs/WebUI map, and enabled hosted `off-robot` CI (`workflow_dispatch` + `timeout-minutes: 45`).
- **Macro Architecture & Publication Hygiene (#486 / #487):**
  - Decomposed `guardian/orchestrator.py` into focused mixins (`guard_patrol.py`, `wave_tracking.py`, `verb_look_at.py`, `sleep_noise.py`, `subconscious_supervisor.py`), extracted `llm_helpers.py`, `stt_client.py`, `llm_streaming.py`, `tts_streaming.py`, `turn_latency.py`, and `local_connection.py` from `conversation/local_pipeline.py`, and extracted `webui/schemas.py` and `webui/middleware.py` from `server.py` (with FastAPI `lifespan` startup handling).
  - Eliminated all module-level subpackage import N-cycles (`core/sdk_limits.py`, `core/conscious_hook.py`, `rover/charge_session.py`) enforced by `tests/unit/core/test_architecture_dag.py`.
  - Added root `LICENSE` (Apache-2.0), `SECURITY.md`, `CONTRIBUTING.md`, `CHANGELOG.md`, `.github/` issue/PR templates, and `docs/ARCHITECTURE.md`.
  - Excluded internal `scripts` and `e2e_acceptance` tooling from the distributed wheel and enforced tightened Ruff (`F, E7, E9` across production, scripts, bin, and `tests/`), privacy/hygiene, and strict pytest collection gates in CI.
- **Guardian & Motor-Handoff Hardening (#484 / #485):**
  - Fixed `Guardian._publish_guard_state(False)` to pass `preserve_guard=False` so guard disengage/rollback/reconcile/e-stop clears `guard_mode_engaged` on disk.
  - Cleared `_look_at_busy` in `Guardian._cancel_look_at` only when the joined look-at thread has exited (`not t.is_alive()`).
  - Guarded `test_mcp_server.py` with `pytest.importorskip("mcp.server.fastmcp")` for `mcp` 2.x compatibility.

## 2026-12 — Voice Split, WebUI Split & Safety Hardening

- **Stop Receipt Validation & Provider Isolation (#482 / #483):** Validated distinct stop receipts and isolated live voice provider badges across calls.
- **Confirmed Voice Route Preservation (#480 / #481):** Preserved confirmed live voice routes during long calls and cleared state cleanly on termination.
- **Split WebUI Companion & Workbench (#478 / #479):** Split the WebUI into Companion, Operations, and Studio surfaces with parity tests.
- **Voice Ownership Split & Serialized Motor Handoffs (#476 / #477):** Isolated Reachy voice worker ownership (Haru primary with guarded GPT-Live fallback), allowlisted subprocess env, and serialized Guardian motor handoffs.
- **Bounded Retries & Rover Controls (#473 / #474 / #475):** Added fresh chassis charge interlock for Rover drive, local Rover 6WD costume picker, and bounded serial/startup retries.

## 2026-11 — Recovery, Evidence Contracts & Local Conversation

- **Offline Reconciliation & Restricted Artifact Guard (#227 / #239 / #290):** Added read-only git inventory tooling and restricted-artifact classifier.
- **11-Stage Hardware E2E Evidence Contracts (#234 / #236):** Enforced ordered safety-receipt verification across all 11 hardware stages.
- **Cross-Process Guardian State Flock (#305 / #321):** Protected `write_guardian_state` with cross-process `flock` merge semantics.

## 2026-10 — Wave-to-Chat & Statue Boot

- **Wave-to-Chat & Statue Boot (#48 / #49):** Boot into calm `statue` posture with camera wave detection (`yolov8n-pose` when weights exist on disk) and wake-word activation.

## 2026-08 — Glance-First WebUI, Look-At & Sleep Safety

- **Simple/Full Kiosk WebUI:** Added draggable 3D pose HUD, Puppet overlay, live camera poster, and audio RMS/band strip.
- **One-Shot Look-At:** Added `POST /look_at` open-vocabulary search with single-motor-owner arbitration and E-STOP priority.
- **Motor & Servo Hardening:** Added antenna 0.08 rad deadband, torque release at rest, and upright forward-facing exit from Sleep.
