"""Ephemeral IPC path registry — catalog of ``/tmp/reachy-*`` (and kin) contracts.

This is a **discovery + documentation** layer. Live writers and readers still
use their existing helpers (``live_contracts.*_file()``, ``announce_marker_path``,
``motor_state.state_file``, etc.). Defaults stay on tmpfs for IPC compatibility;
each entry's env var (when set) wins over the default, matching those modules.

Use this module when you need:

* a single list of known ephemeral IPC paths
* ``path_for(name)`` resolution (env → default) without importing every producer
* docs that stay in sync with code constants

Canonical live APIs (do not replace these call sites):

* :mod:`reachy_subconscious_expression_app.core.live_contracts` — guardian state,
  transcript, conv backend/pid, request verbs, camera frame, guard pan/pitch/patrol
* :mod:`reachy_subconscious_expression_app.core.announce_marker` — activity chip
  (registered here as ``announce_marker``; default ``/tmp/announce/last.ts``)

Persistent (XDG) state lives under :mod:`state_paths` and is **not** listed here.
See ``docs/EPHEMERAL_PATHS.md`` for the operator-facing table (including paths
without an env override and legacy /tmp names that migrated to XDG).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Mapping

# Each entry:
#   default   — absolute path string used when env is unset
#   env       — environment variable name (must be non-empty)
#   writer    — primary writer module / role (documentation)
#   reader    — primary reader module / role (documentation)
#   purpose   — short description
#   ephemeral — always True in this registry (tmpfs / wiped on reboot by design)
#
# Keys are stable registry names for path_for() / tooling.

EPHEMERAL_PATHS: dict[str, dict[str, Any]] = {
    # --- live_contracts (M59+) ---
    "rover_charge_status": {
        "default": "/tmp/reachy-rover-charge-status.json",
        "env": "REACHY_ROVER_CHARGE_STATUS_FILE",
        "writer": "integrations/rover_charge",
        "reader": "webui GET /state",
        "purpose": "Expiring read-only rover cable state",
        "ephemeral": True,
    },
    "guardian_state": {
        "default": "/tmp/reachy-guardian-state.json",
        "env": "REACHY_GUARDIAN_STATE_FILE",
        "writer": "guardian/orchestrator (live_contracts.write_guardian_state)",
        "reader": "webui, mcp_server, conv tools (live_contracts.read_guardian_state)",
        "purpose": "Lifecycle state snapshot (listening/awake/guard/…)",
        "ephemeral": True,
    },
    "transcript": {
        "default": "/tmp/reachy-transcript.jsonl",
        "env": "REACHY_TRANSCRIPT_FILE",
        "writer": "bin/transcript_to_motion (live_contracts.append_transcript_event)",
        "reader": "webui state + activations (live_contracts.read_transcript_events)",
        "purpose": "Bounded live transcript + categorisation feed",
        "ephemeral": True,
    },
    "conv_backend": {
        "default": "/tmp/reachy-conv-backend.json",
        "env": "REACHY_CONV_BACKEND_FILE",
        "writer": "bin/conv_motorless (live_contracts.write_conv_backend)",
        "reader": "webui routing/state (live_contracts.read_conv_backend)",
        "purpose": "Active conversation backend identity (model, mode)",
        "ephemeral": True,
    },
    "voice_path": {
        "default": "/tmp/reachy-voice-path.json",
        "env": "REACHY_VOICE_PATH_FILE",
        "writer": "conversation pipeline (live_contracts.write_voice_path)",
        "reader": "webui routing/state (live_contracts.read_voice_path)",
        "purpose": "Live voice path + reason + writer pid (missing/dead → configured label)",
        "ephemeral": True,
    },
    "conv_pid": {
        "default": "/tmp/reachy-conv.pid",
        "env": "REACHY_CONV_PIDFILE",
        "writer": "bin/conv_motorless (live_contracts.write_conv_pid)",
        "reader": "guardian (live_contracts.read_conv_pid) for terminate_conv",
        "purpose": "Conversation process PID for e-stop terminate",
        "ephemeral": True,
    },
    "guardian_request": {
        "default": "/tmp/reachy-guardian-request.txt",
        "env": "REACHY_GUARDIAN_REQUEST_FILE",
        "writer": "webui control routes (live_contracts.write_guardian_request)",
        "reader": "guardian orchestrator poll loop",
        "purpose": "One-shot control verbs (sleep/wake/kill_motors/…)",
        "ephemeral": True,
    },
    "camera_frame": {
        "default": "/tmp/reachy-camera-frame.jpg",
        "env": "REACHY_CAMERA_FRAME_FILE",
        "writer": "guardian guard patrol (live_contracts.write_camera_frame)",
        "reader": "webui guard stream + wake_models",
        "purpose": "Latest JPEG for Guard live view / look-at / kiosk",
        "ephemeral": True,
    },
    "rtsp_pid": {
        "default": "/tmp/reachy-rtsp.pid",
        "env": "REACHY_RTSP_PID_FILE",
        "writer": "behaviours.camera_stream (in-repo RTSP publisher)",
        "reader": "behaviours.camera_stream.publisher_running",
        "purpose": "PID of the in-repo RTSP publisher process",
        "ephemeral": True,
    },
    "rtsp_fps": {
        "default": "/tmp/reachy-rtsp-fps",
        "env": "REACHY_RTSP_FPS_FILE",
        "writer": "behaviours.camera_stream.set_publish_fps",
        "reader": "behaviours.rtsp_publisher (live fps, 0.2 Sleep hold / 1 Statue / 5 awake)",
        "purpose": "Requested RTSP republish rate; publisher re-reads without restart",
        "ephemeral": True,
    },
    "look_at_request": {
        "default": "/tmp/reachy-look-at-request.json",
        "env": "REACHY_LOOK_AT_REQUEST_FILE",
        "writer": "webui POST /look_at (via guardian verb) / guardian when Guard owns motors",
        "reader": "guardian look-at oneshot / guard PatrolController",
        "purpose": "One-shot free-text look-at query for the motor owner",
        "ephemeral": True,
    },
    "look_at_result": {
        "default": "/tmp/reachy-look-at-result.json",
        "env": "REACHY_LOOK_AT_RESULT_FILE",
        "writer": "guardian look-at oneshot / patrol on_look_at",
        "reader": "webui POST/GET /look_at",
        "purpose": "Last look-at outcome (ok/reason/bbox/offsets)",
        "ephemeral": True,
    },
    "guard_pan_request": {
        "default": "/tmp/reachy-guard-pan-request",
        "env": "REACHY_GUARD_PAN_REQUEST_FILE",
        "writer": "webui guard_gallery (live_contracts.write_pan_request)",
        "reader": "guard PatrolController (consume_pan_request)",
        "purpose": "One-shot manual pan direction or angle token",
        "ephemeral": True,
    },
    "guard_head_pitch": {
        "default": "/tmp/reachy-guard-head-pitch",
        "env": "REACHY_GUARD_HEAD_PITCH_FILE",
        "writer": "webui guard_gallery (live_contracts.write_head_pitch)",
        "reader": "guard PatrolController (read_head_pitch)",
        "purpose": "Sticky commanded head pitch degrees for patrol",
        "ephemeral": True,
    },
    "guard_patrol_enabled": {
        "default": "/tmp/reachy-guard-patrol-enabled",
        "env": "REACHY_GUARD_PATROL_ENABLED_FILE",
        "writer": "webui guard_gallery (live_contracts.write_patrol_enabled)",
        "reader": "guard PatrolController (read_patrol_enabled)",
        "purpose": "Sticky patrol auto-sweep on/off flag",
        "ephemeral": True,
    },
    # --- announce marker (not under /tmp/reachy-* but same IPC family) ---
    "announce_marker": {
        "default": "/tmp/announce/last.ts",
        "env": "REACHY_ANNOUNCE_MARKER_FILE",
        "writer": "core.announce_marker.write_announce_marker (bin/announce, webui, guardian)",
        "reader": "core.announce_marker.read_announce_marker (webui state_source, mcp)",
        "purpose": "Last activity / announce chip (unix-ts + message)",
        "ephemeral": True,
    },
    "rover_gate": {
        "default": "/tmp/reachy-rover-gate.json",
        "env": "REACHY_ROVER_GATE_FILE",
        "writer": "rover.gate CLI (a human at a terminal; never a model tool)",
        "reader": "rover.tools (status, consume_move, disarm)",
        "purpose": "Rover motion gate grant: short window + small move budget (absent = disarmed)",
        "ephemeral": True,
    },
    "own_speech": {
        "default": "/tmp/reachy-own-speech-until",
        "env": "REACHY_OWN_SPEECH_FILE",
        "writer": "guardian.noise_wake.note_own_speech_until (out-of-process speech)",
        "reader": "guardian.noise_wake.own_speech_active (noise-to-Statue gate)",
        "purpose": "Unix time until which Reachy itself is speaking (not noise)",
        "ephemeral": True,
    },
    # --- motor lock + body state ---
    "motor_lock": {
        "default": "/tmp/reachy-motor.lock",
        "env": "REACHY_MOTOR_LOCK",
        "writer": "core.motor_lock (acquire)",
        "reader": "core.motor_lock (contention / flock)",
        "purpose": "L2 fcntl exclusive motor-owner lock",
        "ephemeral": True,
    },
    "motor_heartbeat": {
        "default": "/tmp/reachy-motor-heartbeat.json",
        "env": "REACHY_MOTOR_HEARTBEAT",
        "writer": "core.motor_lock (heartbeat thread)",
        "reader": "ops / DEPLOY checks; motor_lock peer freshness",
        "purpose": "Motor-owner heartbeat (pid, name, started_at)",
        "ephemeral": True,
    },
    "motor_state": {
        "default": "/tmp/reachy-motor-state.json",
        "env": "REACHY_MOTOR_STATE_FILE",
        "writer": "subconscious.motor_state (motion_executor / service)",
        "reader": "webui signals snapshot",
        "purpose": "Live primitive/play + motors-at-rest contract",
        "ephemeral": True,
    },
    "joint_positions": {
        "default": "/tmp/reachy-joint-positions.json",
        "env": "REACHY_JOINT_POSITIONS_FILE",
        "writer": "subconscious.motor_state (watchdog publish)",
        "reader": "webui 3D head pose; activity_diary posture",
        "purpose": "Live head/antenna joint snapshot",
        "ephemeral": True,
    },
    # --- desires + activity ---
    "desires": {
        "default": "/tmp/reachy-desires.jsonl",
        "env": "REACHY_DESIRES_PATH",
        "writer": "conscious tools, notifications, MCP, narrator (core.queue)",
        "reader": "subconscious-body service (DesiresQueue.drain)",
        "purpose": "Cross-process motion/TTS desires FIFO",
        "ephemeral": True,
    },
    "activity": {
        "default": "/tmp/reachy-activity.ts",
        "env": "REACHY_ACTIVITY_FILE",
        "writer": "conversation / conscious activity stamps",
        "reader": "guardian inactivity watchdog (guard_config.ACTIVITY_FILE)",
        "purpose": "Last user/assistant activity mtime for idle-sleep",
        "ephemeral": True,
    },
    "conv_activity": {
        "default": "/tmp/reachy-conv-activity.ts",
        "env": "REACHY_CONV_ACTIVITY_FILE",
        "writer": "conscious.conv_activity (ConvMovementBridge touchpoints)",
        "reader": "subconscious motor nap deferral",
        "purpose": "Conversation-live heartbeat (defer motor nap mid-chat)",
        "ephemeral": True,
    },
    # --- ambient / audio ---
    "ambient_noise": {
        "default": "/tmp/reachy-ambient-noise.json",
        "env": "REACHY_AMBIENT_NOISE_FILE",
        "writer": "audio.ambient_noise publisher",
        "reader": "auto_quiet, antenna, webui signals, motion_executor",
        "purpose": "Live ambient RMS / noise-band snapshot",
        "ephemeral": True,
    },
    "ambient_noise_history": {
        "default": "/tmp/reachy-ambient-noise-history.json",
        "env": "REACHY_AMBIENT_NOISE_HISTORY_FILE",
        "writer": "audio.ambient_noise (full deque rewrite each tick)",
        "reader": "webui state (history chart)",
        "purpose": "RAM-backed ambient noise time-series snapshot",
        "ephemeral": True,
    },
    # --- expression / TTS caches ---
    "primitive_recency": {
        "default": "/tmp/reachy-primitive-recency.json",
        "env": "REACHY_RECENCY_FILE",
        "writer": "expression.recency (motion executor on play)",
        "reader": "primitive pickers + webui recency API",
        "purpose": "Anti-repetition fire timestamps for dances/emotions",
        "ephemeral": True,
    },
    "tts_latency": {
        "default": "/tmp/reachy-tts-latency.json",
        "env": "REACHY_TTS_LATENCY_FILE",
        "writer": "tts.latency tracker",
        "reader": "motion_executor (synth head-start decisions)",
        "purpose": "Per-voice TTS latency EMA",
        "ephemeral": True,
    },
    "wake_cache_dir": {
        "default": "/tmp/reachy-wake-greetings",
        "env": "REACHY_WAKE_CACHE_DIR",
        "writer": "tts.wake_cache (prebuild)",
        "reader": "tts.wake_cache (get_cached_wav)",
        "purpose": "Pre-synthesised wake-greeting WAV directory",
        "ephemeral": True,
    },
    "chat_history": {
        "default": "/tmp/reachy-chat-history.jsonl",
        "env": "REACHY_CHAT_HISTORY_FILE",
        "writer": "conscious.transcript_tap",
        "reader": "subconscious.expression_llm",
        "purpose": "Recent chat turns for ambient expression chooser",
        "ephemeral": True,
    },
    # --- guard gallery + power + misc ---
    "guard_gallery_dir": {
        "default": "/tmp/reachy-guard-gallery",
        "env": "REACHY_GUARD_GALLERY_DIR",
        "writer": "guard.gallery (patrol captures)",
        "reader": "webui guard gallery routes",
        "purpose": "Guard-mode captured frame gallery root",
        "ephemeral": True,
    },
    "power_state": {
        "default": "/tmp/reachy-power-state.json",
        "env": "REACHY_POWER_STATE_FILE",
        "writer": "behaviours.power PowerController",
        "reader": "webui / feature profile consumers",
        "purpose": "Live power source + feature profile contract",
        "ephemeral": True,
    },
    "boot_chime_wav": {
        "default": "/tmp/reachy-boot-chime.wav",
        "env": "REACHY_BOOT_CHIME_WAV",
        "writer": "behaviours.boot_chime (synth/copy)",
        "reader": "behaviours.boot_chime (playback)",
        "purpose": "Rendered boot-chime WAV on tmpfs",
        "ephemeral": True,
    },
    "narrator_state": {
        "default": "/tmp/reachy-narrator-state.json",
        "env": "NARRATOR_STATE_FILE",
        "writer": "narrator service",
        "reader": "narrator service / ops",
        "purpose": "Narrator process live state",
        "ephemeral": True,
    },
    # --- previously hard-coded stragglers (registered 2026-07-10 sweep) ---
    "conv_alive": {
        "default": "/tmp/reachy-conv-alive",
        "env": "REACHY_CONV_ALIVE_FILE",
        "writer": "agents.completion_handler / conv session",
        "reader": "audio.ambient_noise (mic gate); completion routing",
        "purpose": "Conv-app alive heartbeat (mtime ≤30s = mic owned elsewhere)",
        "ephemeral": True,
    },
    "active_last_detection_json": {
        "default": "/tmp/active_last_detection.json",
        "env": "REACHY_ACTIVE_LAST_DETECTION_JSON",
        "writer": "guardian orchestrator (active tracking)",
        "reader": "webui glance /active/last_detection",
        "purpose": "Last person/face detection metadata for Glance UI",
        "ephemeral": True,
    },
    "active_last_detection_jpg": {
        "default": "/tmp/active_last_detection.jpg",
        "env": "REACHY_ACTIVE_LAST_DETECTION_JPG",
        "writer": "guardian orchestrator (active tracking)",
        "reader": "webui glance /active/last_detection.jpg",
        "purpose": "Last person/face detection JPEG for Glance UI",
        "ephemeral": True,
    },
}


def known_names() -> list[str]:
    """Stable sorted registry keys."""
    return sorted(EPHEMERAL_PATHS)


def get_entry(name: str) -> Mapping[str, Any]:
    """Return the registry dict for ``name``. Raises ``KeyError`` if unknown."""
    try:
        return EPHEMERAL_PATHS[name]
    except KeyError as e:
        raise KeyError(
            f"unknown ephemeral path {name!r}; known: {', '.join(known_names())}"
        ) from e


def path_for(name: str) -> Path:
    """Resolve ``name``: non-empty env override, else registry default.

    Mirrors ``live_contracts._resolve`` / ``announce_marker_path`` semantics.
    Does not create the path. Unknown names raise ``KeyError``.
    """
    entry = get_entry(name)
    env_name = str(entry["env"])
    raw = (os.environ.get(env_name) or "").strip()
    if raw:
        return Path(raw)
    return Path(str(entry["default"]))


def default_for(name: str) -> Path:
    """Registry default path (ignores env)."""
    return Path(str(get_entry(name)["default"]))


def env_for(name: str) -> str:
    """Environment variable name for ``name``."""
    return str(get_entry(name)["env"])
