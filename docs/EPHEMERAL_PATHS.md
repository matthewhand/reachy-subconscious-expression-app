# Ephemeral IPC paths

Cross-process contracts that live on **tmpfs** (`/tmp`, RAM-backed on the Pi).
They are wiped on reboot by design — correct for live state, locks, and
one-shot control channels.

**Discoverability**

| Layer | Role |
| --- | --- |
| This doc | Operator / human catalog |
| `core/ephemeral_paths.py` | Code registry: defaults, env names, `path_for(name)` |
| `core/live_contracts.py` | Canonical read/write API for M59 guardian/transcript/conv/camera/guard IPC |
| `core/announce_marker.py` | Canonical read/write for the activity chip |
| `core/state_paths.py` | **Persistent** XDG state (`~/.local/state/reachy/`) — not ephemeral |

Defaults stay under `/tmp/reachy-*` (or the long-standing `/tmp/announce/last.ts`)
for IPC compatibility. Every env-overridable path resolves **env first, then
default**. Canonical modules call ``path_for("…")`` (or expose helpers that do);
do not re-hardcode the same default string in new code.

---

## Registry table (env-overridable ephemeral)

| Path default | Env override | Writer | Reader | Purpose | Ephemeral? |
| --- | --- | --- | --- | --- | --- |
| `/tmp/reachy-guardian-state.json` | `REACHY_GUARDIAN_STATE_FILE` | guardian orchestrator (`live_contracts.write_guardian_state`) | webui, mcp, conv tools | Lifecycle state snapshot | yes |
| `/tmp/reachy-transcript.jsonl` | `REACHY_TRANSCRIPT_FILE` | transcript bridge (`append_transcript_event`) | webui state / activations | Bounded live transcript feed | yes |
| `/tmp/reachy-conv-backend.json` | `REACHY_CONV_BACKEND_FILE` | conv app (`write_conv_backend`) | webui routing / state | Active conv backend identity | yes |
| `/tmp/reachy-voice-path.json` | `REACHY_VOICE_PATH_FILE` | conversation pipeline (`write_voice_path`) | webui routing / state | Live voice path + reason + writer pid (live pid stays visible; missing/dead → configured label) | yes |
| `/tmp/reachy-conv.pid` | `REACHY_CONV_PIDFILE` | conv app (`write_conv_pid`) | guardian (terminate_conv) | Conv process PID | yes |
| `/tmp/reachy-guardian-request.txt` | `REACHY_GUARDIAN_REQUEST_FILE` | webui control routes | guardian poll loop | One-shot control verbs | yes |
| `/tmp/reachy-camera-frame.jpg` | `REACHY_CAMERA_FRAME_FILE` | guard patrol (`write_camera_frame`) | webui stream, wake models | Latest Guard JPEG | yes |
| `/tmp/reachy-rtsp.pid` | `REACHY_RTSP_PID_FILE` | camera_stream publisher | camera_stream.publisher_running | In-repo RTSP publisher PID | yes |
| `/tmp/reachy-rtsp-fps` | `REACHY_RTSP_FPS_FILE` | camera_stream.set_publish_fps | rtsp_publisher | Live RTSP fps (0.2 Sleep hold / 1 Statue / 5 awake) | yes |
| `/tmp/reachy-guard-pan-request` | `REACHY_GUARD_PAN_REQUEST_FILE` | webui guard routes | PatrolController consume | One-shot pan token | yes |
| `/tmp/reachy-guard-head-pitch` | `REACHY_GUARD_HEAD_PITCH_FILE` | webui guard routes | PatrolController read | Sticky head pitch (deg) | yes |
| `/tmp/reachy-guard-patrol-enabled` | `REACHY_GUARD_PATROL_ENABLED_FILE` | webui guard routes | PatrolController read | Sticky patrol on/off | yes |
| `/tmp/announce/last.ts` | `REACHY_ANNOUNCE_MARKER_FILE` | `announce_marker.write_*` (bin/announce, webui, guardian) | webui / mcp `read_announce_marker` | Activity / last-announce chip | yes |
| `/tmp/reachy-own-speech-until` | `REACHY_OWN_SPEECH_FILE` | `noise_wake.note_own_speech_until` (out-of-process speech) | guardian noise-to-Statue gate (`own_speech_active`) | Unix time until which Reachy itself is speaking, so its own voice is not noise (#259) | yes |
| `/tmp/reachy-rover-gate.json` | `REACHY_ROVER_GATE_FILE` | `rover.gate` CLI (a human at a terminal; never a model tool) | `rover.tools` (status, spend a move, disarm) | Rover motion gate grant: short window + small move budget. Absent means disarmed (#268) | yes |
| `/tmp/reachy-motor.lock` | `REACHY_MOTOR_LOCK` | `motor_lock` acquire | `motor_lock` flock | L2 exclusive motor lock | yes |
| `/tmp/reachy-motor-heartbeat.json` | `REACHY_MOTOR_HEARTBEAT` | `motor_lock` heartbeat | ops / peer freshness | Motor-owner heartbeat | yes |
| `/tmp/reachy-motor-state.json` | `REACHY_MOTOR_STATE_FILE` | subconscious motor_state | webui signals | Live primitive / motors-at-rest | yes |
| `/tmp/reachy-joint-positions.json` | `REACHY_JOINT_POSITIONS_FILE` | motor watchdog publish | webui 3D pose, diary | Live joints snapshot | yes |
| `/tmp/reachy-desires.jsonl` | `REACHY_DESIRES_PATH` | tools / notify / MCP / queue | subconscious-body drain | Motion/TTS desires FIFO | yes |
| `/tmp/reachy-activity.ts` | `REACHY_ACTIVITY_FILE` | conv / conscious stamps | guardian idle watchdog | Last activity mtime | yes |
| `/tmp/reachy-conv-activity.ts` | `REACHY_CONV_ACTIVITY_FILE` | `conv_activity` bridge | subconscious nap deferral | Conversation-live heartbeat | yes |
| `/tmp/reachy-ambient-noise.json` | `REACHY_AMBIENT_NOISE_FILE` | ambient_noise publisher | auto_quiet, antenna, webui | Live noise-band snapshot | yes |
| `/tmp/reachy-ambient-noise-history.json` | `REACHY_AMBIENT_NOISE_HISTORY_FILE` | ambient_noise (deque rewrite) | webui history chart | RAM noise time-series | yes |
| `/tmp/reachy-primitive-recency.json` | `REACHY_RECENCY_FILE` | expression.recency on play | pickers + webui | Anti-repetition store | yes |
| `/tmp/reachy-tts-latency.json` | `REACHY_TTS_LATENCY_FILE` | tts.latency tracker | motion_executor | Per-voice TTS EMA | yes |
| `/tmp/reachy-wake-greetings/` | `REACHY_WAKE_CACHE_DIR` | tts.wake_cache prebuild | wake_cache playback | Pre-synth wake WAV cache dir | yes |
| `/tmp/reachy-chat-history.jsonl` | `REACHY_CHAT_HISTORY_FILE` | conscious.transcript_tap | expression_llm | Recent chat for ambient LLM | yes |
| `/tmp/reachy-guard-gallery/` | `REACHY_GUARD_GALLERY_DIR` | guard.gallery captures | webui gallery | Guard frame gallery root | yes |
| `/tmp/reachy-power-state.json` | `REACHY_POWER_STATE_FILE` | behaviours.power | webui / features | Power source + profile | yes |
| `/tmp/reachy-boot-chime.wav` | `REACHY_BOOT_CHIME_WAV` | boot_chime synth | boot_chime play | Boot chime WAV | yes |
| `/tmp/reachy-narrator-state.json` | `NARRATOR_STATE_FILE` | narrator service | narrator / ops | Narrator live state | yes |

Code mirror: registry keys in `EPHEMERAL_PATHS` match the “purpose” rows above
(e.g. `path_for("guardian_state")`, `path_for("announce_marker")`).

---

## Ephemeral paths without a dedicated env override

| Path default | Env override | Writer | Reader | Purpose | Ephemeral? |
| --- | --- | --- | --- | --- | --- |
| `/dev/shm/reachy_tts` or `/tmp/reachy_tts` | — (auto-select tmpfs) | tts.engines synth cache | tts.engines | WAV synth content cache dir | yes |

### Registered later (2026-07-10 sweep)

| Path default | Env override | Registry key | Purpose |
| --- | --- | --- | --- |
| `/tmp/reachy-conv-alive` | `REACHY_CONV_ALIVE_FILE` | `conv_alive` | Conv-app alive heartbeat (≤30s) |
| `/tmp/active_last_detection.json` | `REACHY_ACTIVE_LAST_DETECTION_JSON` | `active_last_detection_json` | Glance person/face meta |
| `/tmp/active_last_detection.jpg` | `REACHY_ACTIVE_LAST_DETECTION_JPG` | `active_last_detection_jpg` | Glance person/face JPEG |

Prefer adding an env + registry entry if a new process needs to relocate these.

---

## Related: persistent state (not ephemeral)

M51 moved operator-surviving state to `~/.local/state/reachy/` via
`state_paths.persistent_path`. Legacy `/tmp/reachy-*` names may still appear in
comments or one-shot migration (`auto_migrate_from_tmp`). Examples:

| Legacy /tmp name | Env override | Current home |
| --- | --- | --- |
| `/tmp/reachy-notifications.jsonl` | `REACHY_NOTIFICATIONS_PATH` | XDG `notifications.jsonl` |
| `/tmp/reachy-pending-notifications.jsonl` | `REACHY_PENDING_NOTIFICATIONS_PATH` | XDG `pending-notifications.jsonl` |
| `/tmp/reachy-coalesce-state.json` | `REACHY_COALESCE_STATE_FILE` | XDG `coalesce-state.json` |
| `/tmp/reachy-notify-snooze.json` | `REACHY_NOTIFY_SNOOZE_FILE` | XDG `notify-snooze.json` |
| `/tmp/reachy-quiet-until` | `REACHY_QUIET_FILE` | XDG `quiet-until` |
| `/tmp/reachy-quiet-source.json` | `REACHY_QUIET_SOURCE_FILE` | XDG `quiet-source.json` |
| `/tmp/reachy-auto-quiet-history.jsonl` | `REACHY_AUTO_QUIET_HISTORY_FILE` | XDG `auto-quiet-history.jsonl` |
| `/tmp/reachy-tts-engine.txt` | `REACHY_TTS_ENGINE_FILE` | XDG `tts-engine.txt` |
| `/tmp/reachy-conv-inject.jsonl` | `REACHY_CONV_INJECT_FILE` | XDG `conv-inject.jsonl` |
| `/tmp/reachy-notify-silence-until` | (milestone announce / migrate pair) | XDG `notify-silence-until` |

Also persistent (never defaulted to live `/tmp` for production history):

* `REACHY_GUARDIAN_STATE_HISTORY_FILE` → XDG `guardian-state-history.jsonl`
* `REACHY_WAKE_EVENT_HISTORY_FILE` → XDG `wake-event-history.jsonl`

See `core/state_paths.py` for the migration list and resolution rules.

---

## Usage notes

```python
from reachy_subconscious_expression_app.core.ephemeral_paths import (
    path_for,
    known_names,
    EPHEMERAL_PATHS,
)

# Resolve with env override (tests / advanced ops)
p = path_for("desires")  # Path from REACHY_DESIRES_PATH or default

# Prefer live APIs for production reads/writes:
from reachy_subconscious_expression_app.core import live_contracts
from reachy_subconscious_expression_app.core.announce_marker import (
    announce_marker_path,
    write_announce_marker,
)
```

Do **not** migrate production defaults off `/tmp` without a coordinated
multi-process cutover — systemd units, folded app, and external greps assume
these paths.
