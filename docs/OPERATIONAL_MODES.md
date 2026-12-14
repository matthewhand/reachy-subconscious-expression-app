# Operational modes & motor ownership

This document is the canonical picture of the robot's **operational modes**
(Chat, Guard, Notification, Sleep), the **motor groups** each one drives, and
the **exclusivity rules** that guarantee two threads never command the same
motor at once ("=disaster").

It complements [`STATE_MACHINE.md`](STATE_MACHINE.md) (the guardian lifecycle
states/transitions). The data model below is code, not prose — see
[`core/motor_groups.py`](../reachy_subconscious_expression_app/core/motor_groups.py)
(descriptive data model). Enforcement lives in the orchestrator + motor lock.

- Mode/motor model + helpers: `core/motor_groups.py`
- Enforcement: `guardian/orchestrator.py` (`_guard_motor_paused`,
  `_subconscious_motor_busy`), `motor_lock.py` (single-owner lock)
- Subconscious motor loop: `subconscious/service.py`,
  `subconscious/motion_executor.py`
- Guard patrol: `guardian/guard_patrol.py` (`_guard_patrol_loop`, mixed into `Guardian`)

---

## 1. Motor groups

The actuators split into three independently ownable groups:

| Group | Joints | Notes |
|-------|--------|-------|
| **BASE** | `body_yaw` | The turntable the whole robot sits on; guard pans it. |
| **HEAD** | `head_pitch`, `head_roll`, `head_yaw` | Commanded as a 4×4 pose via `goto_pose` (the daemon runs the Stewart-platform IK). |
| **ANTENNA** | `antenna_left`, `antenna_right` | Noise-follow idle + expression flicks. Idle in guard. |

> The operator model: *in guard, mostly drive BASE; let detections drive HEAD;
> antennas only move for expressions.* The matrix in §3 encodes exactly that.

### Listening antenna indicator (Sleep and Statue, issue #259)

In Sleep and Statue (including the motors-off Statue rest), the antennas
show what Reachy is listening for. Left and right are Reachy's own sides;
facing the robot, its left antenna is on your right.

| Listening | Reachy's left antenna | Reachy's right antenna |
|-----------|-----------------------|------------------------|
| nothing | 100% down | 100% down |
| wake word (`wake_word_armed`) | up | 100% down |
| noise wake (noise-to-Statue can fire: unlocked Sleep, `noise_wake_enabled`) | 100% down | up |
| both | up | up |

- Up is the SDK home angle (`[-0.1745, 0.1745]` rad, SDK order `[right, left]`). 100% down is the SDK sleep fold (`[-3.05, 3.05]`).
- Noise wake only runs from Sleep, so in Statue the right antenna is down.
- Every other mode (Active, Chat, Guard, Puppet) keeps the antennas up. The indicator never parks them down there.
- The daemon ignores antenna targets while its motor mode is `disabled`. In Sleep or Statue rest the guardian therefore energises briefly (`enable_motors()` pins every joint where it is, so the head stays put), eases the antennas, then disables again. Unpowered, the antennas hold. Subconscious motor writes pause during the move.
- On the live robot the commanded 175° fold stops on the body: about 115–127° with the head in its sleep pose, and as little as ~83° (right antenna) with the Statue peek pose. Anything past ~57° counts as down, so this is "as far down as it physically goes", with no retry loop.
- The guardian re-checks every second. It moves only when the live pose does not already show the wanted state. A move that does not land retries with backoff (15 s, then up to 5 min).
- The guardian state publishes `noise_wake_listening` and `antenna_indicator`.

---

## 2. The two motor-owner threads

At any instant **one thread** is the sole motor writer, enforced by
`motor_lock` (cross-thread + cross-process):

- **`subconscious`** — owns motors in IDLE / CHAT, and for NOTIFICATION
  announcements. Plays expressions/dances via `motion_executor`, antenna idle
  via the noise-follow loop.
- **`patrol`** — owns motors in GUARD. Pans BASE, looks/tracks/alerts with HEAD.
  While it runs, the subconscious is **motor-paused** (`_guard_motor_paused`),
  so it speaks but does not move.

---

## 3. Mode → motor-group control matrix

`DRIVES` = actively commands · `SUPPRESSED` = held still on purpose ·
`DISABLED` = de-energised.

| Mode | Owner | BASE | HEAD | ANTENNA | Mic |
|------|-------|------|------|---------|-----|
| **SLEEP** | — | DISABLED | DISABLED | DISABLED | armed (wake) |
| **IDLE** | subconscious | DRIVES | DRIVES | MOTION POLICY‡ | armed |
| **CHAT** | subconscious | DRIVES | DRIVES | MOTION POLICY‡ | disarmed (VAD) |
| **GUARD** | patrol | DRIVES | DRIVES | SUPPRESSED | armed* |
| **NOTIFICATION** | subconscious | DRIVES† | DRIVES† | DRIVES† | n/a (overlay) |

\* guard wake-word is ignored mid-conversation.
† NOTIFICATION rides the subconscious queue; **under guard it is TTS-only**
(motors SUPPRESSED) because the subconscious is motor-paused.
‡ Antenna expression writes follow the antenna motion policy. Idle
noise-follow animation is off by default and uses the `/antenna` switch.

---

## 4. Exclusivity rules

The safety property: **at most one thread drives a given group at a time.**
Because there are only two owner threads, this reduces to: *GUARD can never be
a motor owner at the same time as any subconscious-owned mode.*

```mermaid
graph LR
    subgraph subconscious[owner: subconscious]
        IDLE
        CHAT
        NOTIF[NOTIFICATION]
    end
    subgraph patrol[owner: patrol]
        GUARD
    end
    GUARD <-->|mutually exclusive| IDLE
    GUARD <-->|mutually exclusive| CHAT
    GUARD <-->|mutually exclusive| NOTIF
```

- **GUARD ⊥ CHAT** — the guard wake-word is ignored in LISTENING/THINKING/
  SPEAKING/MUTED; guard also exits on `sleep()`.
- **GUARD ⊥ IDLE / NOTIFICATION** — entering guard sets `_guard_motor_paused`,
  routing every subconscious desire to TTS-only; exiting clears it only once the
  patrol thread is **confirmed stopped** (`_reconcile_guard_patrol_exit`).
- **Same-owner modes (IDLE/CHAT/NOTIFICATION)** serialize on the single
  subconscious thread — no cross-thread collision, so they are *not* exclusive.
- **ENTER race** — the patrol waits on `_subconscious_motor_busy` before its
  first command so it can't collide with an in-flight subconscious write.

`motor_groups.EXCLUSIVE_MODE_PAIRS` encodes these; the invariant is asserted in
`test_cross_owner_motor_modes_must_be_exclusive`.

---

## 5. Per-mode sequence diagrams

### Chat

```mermaid
sequenceDiagram
    actor User
    participant G as Guardian
    participant C as Conscious (conv)
    participant S as Subconscious
    participant M as Motors
    User->>G: wake-word
    G->>G: SLEEPING → IDLE, restore volume
    G->>S: spawn (motor_paused=False)
    G->>M: greet gesture (via desire)
    G->>G: disarm wake-word (M59.7), IDLE → LISTENING
    C->>S: enqueue gesture desires (movement bridge)
    S->>M: play expressions (BASE+HEAD+ANTENNA)
    User->>C: speech (VAD)
    C-->>User: TTS reply
    Note over G: end / sleep verb → terminate conv, re-arm wake-word
```

### Guard

```mermaid
sequenceDiagram
    actor User
    participant G as Guardian
    participant P as Patrol thread
    participant S as Subconscious
    participant Cam as Camera
    participant M as Motors
    User->>G: guard wake-word (alexa) [ignored if mid-chat]
    G->>S: set _guard_motor_paused=True (TTS-only)
    G->>P: start patrol (sole motor driver)
    loop patrol
        P->>Cam: grab frame, detect
        P->>M: pan BASE + level HEAD
        alt intruder detected
            P->>M: look_at + alert emotion (HEAD)
            P->>M: sleep 2s → reset HEAD to neutral
        end
    end
    User->>G: guard wake-word again → stop patrol, resume subconscious
```

### Notification

```mermaid
sequenceDiagram
    participant HA as Home Assistant / MQTT
    participant Q as Notify queue
    participant S as Subconscious (drainer)
    participant M as Motors
    HA->>Q: POST /notify
    S->>Q: drain (≤1/tick), classify → MotionDesire
    alt guard engaged (motor-paused)
        S-->>S: speak announcement only (no motors)
    else not guarding
        S->>M: emotion + speak (BASE+HEAD+ANTENNA)
    end
    Note over S: quiet mode batches non-critical;<br/>critical announces (bounded by a re-announce TTL + cap)
```

### Sleep

```mermaid
sequenceDiagram
    participant G as Guardian
    participant P as Patrol
    participant S as Subconscious
    participant M as Motors
    G->>G: sleep verb / inactivity (idle-mode escalation · §6)
    opt guard engaged
        G->>P: exit guard (stop patrol, clear pause)
    end
    G->>S: stop subconscious
    G->>M: goto_sleep + disable_motors
    G->>G: re-arm wake-word, fade volume, → SLEEPING
    Note over G: only wake-word/verb leaves SLEEPING
```

---

## 6. Idle mode (awake → animate → rest)

`behaviours/idle_mode.py` (policy) + `guardian/idle_controller.py`
(`IdleController` sequencing). **Default ON.**

When a conversation lulls and the robot sits in `IDLE` past the inactivity
threshold (`t_idle_sleep_s`, 300 s) without entering CHAT/GUARD, the guardian
enters **idle mode** rather than either sleeping immediately or idling forever:

- keeps the **wake-word armed** — a wake resumes the conversation at any point;
- every `animate_every_s` (45 s) enqueues one calm "still alive" animation
  (a sway / head-tilt / occasional little dance) through the subconscious, so it
  stays in the **IDLE** column of §3 (subconscious owns motors) — nothing new in
  the ownership model;
- after `sleep_after_s` (900 s) of continuous idling it escalates to a real
  lifecycle **sleep** (§5).

A genuine wake — or any returning activity — leaves idle mode, so a full fresh
idle window must elapse before it animates or rests again. With idle mode **OFF**
the historical behaviour is preserved: sleep when `autosleep` is on, else stay
awake. The pure policy (timing predicates + animation picker) lives in
`behaviours/idle_mode.py`; the per-tick decision in `IdleController`
(`guardian/idle_controller.py`) drives four injected guardian actions
(`sleep` / `touch` / `arm_wake_word` / `animate`) — both unit-tested offline
(`tests/unit/behaviours/test_idle_mode.py`,
`tests/unit/guardian/test_idle_controller.py`).

---

## 7. Operator toggles (read live — no restart)

Persistent operator settings, all on `GET`/`POST`/`DELETE /config` (and the
Settings page); each is re-read live so a change lands on the next utterance /
tick. A change to a *file-backed* toggle takes effect without a restart; only
the code paths that read them load on a guardian restart.

| Toggle | Default | Effect |
|--------|---------|--------|
| `idle_mode` | ON | §6 — animate-then-rest when idle, vs. idle forever. |
| `active_mode` | OFF | §8 — self-initiate a conversation on a noise breach (no wake word); exit if the webcam sees no one. |
| `tts_enabled` | OFF (WIP) | Master gate for subconscious announcement TTS. Off because those voices do not match the conversation agent. |
| `audio_normalize` | OFF | Peak-normalise every TTS clip (lifts quiet engines/voices, e.g. supertonic). Only applies when `tts_enabled` is on. |

On-device **piper** / **supertonic** packages are optional extras (`tts-piper`,
`tts-supertonic`, or `tts` for both). Install or uninstall them from the Voice
tab (admin) to free package + model-cache disk; shared deps like
`onnxruntime` are never removed.
| `notify_expression` | ON | OFF = notifications are speech-only (drop the body gesture). |
| `autosleep` | OFF | Rest motors after N seconds idle — the fallback path when idle mode is OFF. |
| `antenna` | OFF | Antennas follow room-noise level. |

### LLM-backend health

The LLM-backed features (notification classify / interpret / batch summary, and
the expression selector) **silently fall back to rules** on any backend failure.
`llm/health.py` records each call's outcome (ok / failed + latency) and
`GET /llm/health` + the Overview dashboard card surface whether the analysis LLM
is configured and how each feature fared on its most recent call — so a degraded
backend is visible instead of only showing up as "the robot stopped being
clever".

---

## 8. Active mode (self-initiate on noise, exit if no one is there)

`behaviours/active_mode.py` (policy) + `guardian/active_controller.py`
(`ActiveModeController`) + the guardian's `_active_mode_loop`. **DEFAULT OFF.**

When on, while the robot is awake-but-idle the guardian watches the ambient-noise
band; an **upward breach** into a higher band (someone spoke into a quiet room)
plays a chime and starts a conversation through the synthetic-wake seam
(`_on_wake_event` score=1.0) — **no wake word**. Only *after* that trigger does
the webcam come on: every ~10 s it grabs a frame and runs the guard person
detector. A sighting keeps the conversation alive (and re-arms the window); if no
one is seen for `presence_grace_s` (default 15 min) the noise was spurious, so it
terminates the conversation, turns the camera off, and holds a `cooldown_s`
lockout before it will self-engage again.

### Engage → presence → abort (sequence)

```mermaid
sequenceDiagram
    participant Room
    participant Pub as Ambient publisher
    participant AC as Active loop (guardian)
    participant Ctl as ActiveModeController
    participant Conv as Conversation
    participant Cam as Webcam + detector

    Note over AC: active mode ON, robot IDLE
    Pub->>AC: noise band (~every 5s)
    Room->>Pub: someone speaks ("hello")
    Pub->>AC: band breaches up (quiet -> normal)
    AC->>Ctl: on_noise_sample(normal, idle=true)
    Ctl->>Conv: chime + start conversation<br/>(synthetic wake, no wake word)
    Ctl->>Cam: turn on
    Note over Conv: IDLE -> LISTENING

    loop ~every 10s while engaged
        AC->>Cam: grab frame + detect person
        alt person seen
            Cam-->>Ctl: present — re-arm the window
        else no one for presence_grace_s
            Ctl->>Conv: terminate (spurious trigger)
            Ctl->>Cam: turn off
            Note over Ctl: arm cooldown -> back to IDLE
        end
    end
```

### Active-mode states

```mermaid
stateDiagram-v2
    [*] --> Watching: active mode ON, robot IDLE
    Watching --> Engaged: upward noise breach (chime + self-initiate)
    Engaged --> Watching: conversation ends (person was there / natural end)
    Engaged --> Cooldown: no person for presence_grace_s (terminate conv)
    Cooldown --> Watching: cooldown_s elapsed
    Watching --> [*]: active mode OFF
    Engaged --> [*]: active mode OFF
```

Notes: the breach is the upward **edge** only (a continuously loud room does not
re-fire); the camera is off in `Watching` (it comes on only in `Engaged`, after a
trigger); and the loop self-heals — if the conversation ends by any path the next
tick sees the robot idle again and returns to `Watching`. Config is live
(no restart) via `GET`/`PUT /config/active_mode` or the Settings page:
`{enabled, min_level, presence_grace_s, cooldown_s}`.
