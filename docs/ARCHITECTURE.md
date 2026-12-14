# System Architecture

> **Interactive SVG view:** served live by the WebUI at `/static/architecture.html` (source: [`reachy_subconscious_expression_app/webui/static/architecture.html`](../reachy_subconscious_expression_app/webui/static/architecture.html)).

## Topology

```mermaid
flowchart TB
    subgraph Lifecycle["Guardian & Lifecycle"]
        Orch["guardian/orchestrator.py (Guardian facade)"]
        Patrol["guardian/guard_patrol.py"]
        Wave["guardian/wave_tracking.py"]
        Verb["guardian/verb_look_at.py"]
        Sleep["guardian/sleep_noise.py"]
        Sup["guardian/subconscious_supervisor.py"]
        VoiceProc["guardian/voice_process.py (allowlisted worker)"]
        Orch --- Patrol & Wave & Verb & Sleep & Sup & VoiceProc
    end

    subgraph Cognition["Conscious & Conversation"]
        ConvMgr["conscious/conv_manager.py"]
        LocalPipe["conversation/local_pipeline.py + stt_client + llm_streaming + tts_streaming + turn_latency"]
        Pipecat["conversation/pipecat_client.py"]
        Haru["conversation/haru_client.py + voice_worker.py"]
        ConvMgr --> LocalPipe & Pipecat & Haru
    end

    subgraph Body["Subconscious Motor Owner"]
        Queue["core/queue.py (DesiresQueue)"]
        SubSvc["subconscious/service.py"]
        Motion["subconscious/motion_executor.py"]
        MotorLock["core/motor_lock.py + daemon_motors.py"]
        Queue --> SubSvc --> Motion --> MotorLock
    end

    subgraph Surfaces["Control, Vision & Peripherals"]
        WebUI["webui/server.py + schemas.py + middleware.py + routers/"]
        GuardVis["guard/patrol.py + vision.py + look_at.py"]
        Rover["rover/ (guarded 6WD serial + charge interlock)"]
        MCP["mcp_server/server.py + integrations/"]
    end

    Orch -->|lifecycle & motor handoff| SubSvc
    Orch -->|start / stop / routing| ConvMgr
    Orch -->|patrol owner| GuardVis
    WebUI -->|verbs & state| Orch
    WebUI -->|desires| Queue
    ConvMgr -->|expressions & tools| Queue
    ConvMgr -->|wheel commands| Rover
```

## Core Invariants

1. **Single Motor Owner:** Hardware motion is serialized through `core/motor_lock.py`, `daemon_motors.py`, and Guardian motor-handoff flags (`_guard_motor_paused`, `_look_at_busy`, `_antenna_indicator_busy`, `_chat_track_busy`). Neither the conscious thread nor the WebUI commands actuators concurrently.
2. **Separated Voice Ownership:** The voice worker runs in an isolated subprocess (`guardian/voice_process.py`) with an explicit environment allowlist (`Haru` primary with guarded `GPT-Live` fallback), keeping credentials and audio locks isolated.
3. **E-STOP & Sleep Lock Precedence:** `kill_motors` latches torque off persistently across restarts until `enable_motors`; `sleep_lock` suppresses wake-word and wave triggers.
4. **Processing Scope Fail-Closed (`core/processing_scope.py`):** `device`, `lan`, and `cloud` scopes reject calls when required local/LAN endpoints are absent rather than silently falling back to cloud egress.
5. **Ephemeral vs Persistent State (`core/ephemeral_paths.py`, `core/state_paths.py`):** Live runtime IPC files live on tmpfs (`/tmp/reachy-*`), while operator config and history persist under XDG (`~/.local/state/reachy/`).

6. **Acyclic Core Layer (`tests/unit/core/test_architecture_dag.py`):** `core/` has zero top-level imports of sibling subpackages (`core/sdk_limits.py`, `core/conscious_hook.py`), and all module-level subpackage edges form a strict DAG with zero N-cycles.

## Macro Package Layout

| Package / Directory | Responsibility |
|---|---|
| `guardian/` | Lifecycle state machine (`orchestrator.py`) + domain mixins (`guard_patrol.py`, `wave_tracking.py`, `verb_look_at.py`, `sleep_noise.py`, `subconscious_supervisor.py`) + `conscious_hook.py` + voice subprocess (`voice_process.py`) |
| `subconscious/` | Desire queue consumer, expression LLM selector, and serialized motion executor (`sdk_limits.py` facade -> `core/sdk_limits.py`) |
| `conscious/` | Conversation manager (`hook.py` -> `core.conscious_hook`), tool registry/index, prompt builder, and async agent delegation |
| `conversation/` | Local STT/LLM/TTS pipeline (`local_pipeline.py` facade + `llm_helpers.py`, `stt_client.py`, `llm_streaming.py`, `tts_streaming.py`, `turn_latency.py`, `local_connection.py`), WebRTC (`pipecat_client.py`), and Haru/GPT-Live voice clients |
| `guard/` | Guard sweep controller, tiered CV (`Haar -> YOLO`), gallery store, and one-shot `look_at` |
| `webui/` | FastAPI server (`server.py` with `lifespan`, `schemas.py`, `middleware.py`), Companion & Workbench split UI, and 31 router modules |
| `core/` | Pure bottom layer: `sdk_limits.py`, `conscious_hook.py`, motor lock, state contracts (`live_contracts.py`), desire queue, credentials, voice profiles, processing scope |
| `behaviours/`, `expression/`, `audio/`, `tts/`, `wakewords/` | Antenna policies, primitive tags/clips, volume/night-amp control, TTS engines, and wake-word listener |
| `rover/`, `ros2/`, `integrations/`, `notifications/`, `agents/`, `mcp_server/` | Guarded 6WD rover adapter & charge interlock (`charge_session.py`, `link.py`), read-only ROS 2 JointState publisher, HA/Slack/MQTT bridges, Hermes async agents, and MCP stdio server |

## Related References

- [Operational Modes & Motor Ownership](OPERATIONAL_MODES.md)
- [State Machine](STATE_MACHINE.md)
- [WebUI Split Parity](WEBUI_SPLIT_PARITY.md)
- [Ephemeral Paths](EPHEMERAL_PATHS.md)
