# Lifecycle state machine & mitigations

This document is the canonical picture of how the **guardian** drives the
robot's lifecycle (sleep ↔ awake ↔ conversation) and the **mitigations** that
make the folded, motor-free conversation loop (M62) coexist safely with the
subconscious that owns the motors.

All diagrams are mermaid so they render in-place on GitHub / VS Code.

- States + valid transitions: `subconscious/state_machine.py`
- Lifecycle logic, control channel, wake handling: `guardian/orchestrator.py`
- Guardian collaborators (decomposition of the orchestrator god-object):
  `guardian/idle_controller.py` (`IdleController` — idle-mode sequencing),
  `guardian/wake_router.py` (`WakeRouter` — the wake-dispatch decision)
- Control verbs: `live_contracts.py`
- Wake-word arm/disarm + detector reset: `wakewords/listener.py`
- Conv-folding seams: `conscious/conv_manager.py`, `conv_tools.py`,
  `conv_prompt.py`, `conv_sleep_tool.py`

---

## 1. The lifecycle state machine

Six states. Transitions are validated centrally (`VALID_TRANSITIONS`); an
illegal transition is logged and rejected rather than silently applied.

```mermaid
stateDiagram-v2
    [*] --> IDLE: boot (motors on, wake-word armed)

    SLEEPING --> IDLE: wake event / wake verb<br/>(only legal exit from sleep)

    IDLE --> LISTENING: conversation starts
    IDLE --> MUTED: mute
    IDLE --> SLEEPING: sleep verb / idle (idle-mode escalation)

    LISTENING --> THINKING: user finished speaking
    LISTENING --> IDLE: conv ends
    LISTENING --> MUTED: mute
    LISTENING --> SLEEPING: sleep verb / go_to_sleep tool

    THINKING --> SPEAKING: reply ready
    THINKING --> IDLE
    THINKING --> MUTED
    THINKING --> SLEEPING: sleep verb

    SPEAKING --> LISTENING: turn handed back
    SPEAKING --> IDLE
    SPEAKING --> MUTED
    SPEAKING --> SLEEPING: sleep verb

    MUTED --> IDLE
    MUTED --> LISTENING
    MUTED --> SLEEPING
```

**Key invariants**

- `SLEEPING` has exactly **one** exit: `IDLE` (reached by a wake event or the
  `wake` verb). You cannot jump from sleep straight into a conversation.
- **Every** awake state can drop to `SLEEPING` — so a sleep request is honoured
  from anywhere in a conversation.
- `IDLE` means *awake, ready to listen* — motors live, wake-word armed,
  subconscious running. It is the hub all paths route through.
- The `IDLE → SLEEPING` drop is not immediate: once idle past `t_idle_sleep_s`
  (300 s) the guardian enters **idle mode** (default ON) — staying in `IDLE`,
  wake-word armed, playing a calm animation every ~45 s — and only escalates to
  `SLEEPING` after a further ~15 min of continuous idling. A wake at any point
  cancels it. See [`OPERATIONAL_MODES.md` §6](OPERATIONAL_MODES.md) and
  `guardian/idle_controller.py`.

---

## 2. Sleep / wake control channel

Sleep and wake are owned by the **guardian**, never by the realtime model.
Anything that wants a lifecycle change writes a one-line *verb* to a file the
guardian polls once a second. This is the same path the WebUI buttons and the
injected `go_to_sleep` tool use — one mechanism, many callers.

```mermaid
flowchart LR
    subgraph Callers
      WUI[WebUI buttons<br/>:8082]
      TOOL[go_to_sleep tool<br/>realtime model · M81]
      MIC[wake-word listener<br/>mic]
    end

    WUI -- "sleep / wake / terminate_conv / kill_motors" --> CH[(control file<br/>/tmp/reachy-guardian-request.txt)]
    TOOL -- "sleep verb" --> CH
    CH -- "polled every 1s" --> G{guardian<br/>_handle_request_verb}
    MIC -- "_on_wake_event(model, score)" --> G

    G -- sleep --> S[sleep&#40;&#41;]
    G -- wake --> W[wake&#40;&#41;]
    G -- terminate_conv --> T[terminate_conv&#40;&#41;]
    G -- kill_motors --> K[disable motors NOW<br/>no animation]

    S --> ST[[stop conv loop<br/>+ stop subconscious<br/>+ re-arm wake-word<br/>→ SLEEPING]]
    W --> WK[[re-energize<br/>+ subconscious up<br/>→ IDLE → LISTENING]]
```

**Verbs** (`live_contracts.py`):

| verb             | effect                                                        |
|------------------|---------------------------------------------------------------|
| `sleep`          | `guardian.sleep()` → stop conv + subconscious, re-arm mic, → `SLEEPING` |
| `wake`           | `guardian.wake()` → leave `SLEEPING`, re-energize, → `IDLE`    |
| `terminate_conv` | kill the conv LLM, re-arm wake-word (no sleep)                 |
| `kill_motors`    | disable motors immediately, **no** `goto_sleep` animation (e-stop) |
| `simulate_wake`  | inject a synthetic wake event (testing / WebUI)               |

---

## 3. Full wake → converse → sleep sequence

This is the end-to-end happy path, including the wake-word arm/disarm and the
folded conv loop sharing the single motor connection.

```mermaid
sequenceDiagram
    autonumber
    participant U as User (voice)
    participant L as Wake-word listener
    participant G as Guardian
    participant C as Conv loop (folded, motor-free)
    participant Sub as Subconscious (motor owner)

    Note over G: state = SLEEPING (mic armed)
    U->>L: "okay nabu"
    L->>G: _on_wake_event(nabu, score)
    G->>G: SLEEPING → IDLE → LISTENING
    G->>L: DISARM wake-word (M59.7)
    G->>Sub: subconscious up (owns motors)
    G->>C: start conv loop in-process<br/>(strip motion tools · M79,<br/>filter prompt · M80,<br/>inject go_to_sleep · M81,<br/>inject delegate_to_agent · M83)

    loop conversation
        U->>C: speech
        C->>Sub: intentions (be amused / say X) — never motor calls
        Sub-->>U: gestures + voice
    end

    U->>C: "go to sleep"
    C->>G: write `sleep` verb (go_to_sleep tool)
    G->>C: stop conv loop  ✅ terminates
    G->>Sub: stop subconscious
    G->>L: RE-ARM wake-word  ⟵ reset detectors (M82)
    G->>G: → SLEEPING
    Note over L: detectors reset, so the<br/>just-fired accumulator can't<br/>instant-trigger a false wake
```

---

## 4. Mitigations: folding the stock conv loop safely (M62)

The stock conversation app expects to **own the robot** — drive motors, run a
head-wobbler, hold its own connection, advertise motion tools, and prompt the
LLM about moving its body. We fold it into our process **motor-free**, sharing
one `ReachyMini` connection, without editing a single vendor file. The pattern
is "**patch a seam, restore in `finally`**": swap module globals / functions for
the duration of a conv session, then put them back.

```mermaid
flowchart TB
    subgraph OneProcess["One process · one ReachyMini connection"]
      direction TB
      Sub["Subconscious thread<br/><b>MOTOR OWNER</b>"]
      Conv["Folded conv loop<br/><b>motor-free guest</b>"]
    end

    Conv -. "patched seams<br/>(restored after session)" .-> M62
    Conv -.-> M79
    Conv -.-> M80
    Conv -.-> M81
    Conv -.-> M82
    Conv -.-> M83

    M62["<b>M62</b> single motor owner<br/>MovementManager → ConvMovementBridge<br/>HeadWobbler → no-op<br/>robot wrapped in _SharedRobotProxy<br/>headless / no-camera / no-gradio"]
    M79["<b>M79</b> strip motion tools<br/>remove dance, head_tracking, move_head,<br/>play_emotion, stop_dance, stop_emotion<br/>keep camera, do_nothing, task_*"]
    M80["<b>M80</b> prompt filter<br/>drop 'head can move' / 'head tracking' lines<br/>+ append 'you do not control your body'"]
    M81["<b>M81</b> inject go_to_sleep tool<br/>model can end the conversation<br/>(writes guardian sleep verb)"]
    M82["<b>M82</b> reset detectors on re-arm<br/>kills instant false wake after sleep"]
    M83["<b>M83</b> inject delegate_to_agent tool<br/>voice hands hard tasks to the<br/>background agent (Hermes), awaits<br/>+ returns the answer as tool output"]
```

| Milestone | Problem it mitigates | Seam patched | Restored? |
|-----------|----------------------|--------------|-----------|
| **M62** | Two owners fighting over motors / connection | `conv_moves.MovementManager`, `conv_hw.HeadWobbler`, robot proxy, launch args | yes, in `finally` |
| **M79** | Model asks for motions the conv loop no longer drives | `core_tools.ALL_TOOLS` + `ALL_TOOL_SPECS` (strip 6 motion tools) | yes |
| **M80** | Stale prompt tells the model it controls its head | `prompts.get_session_instructions` (wrap) + rebind handlers | yes |
| **M81** | Model had no way to end the conversation | `core_tools.ALL_TOOLS` + `ALL_TOOL_SPECS` (add `go_to_sleep`) | yes |
| **M82** | Sleep "didn't stick" — instant false wake re-triggered | detector state reset on disarm→arm edge | n/a (per-cycle) |
| **M83** | Voice model couldn't reach the background agent (Hermes) | `core_tools.ALL_TOOLS` + `ALL_TOOL_SPECS` (add `delegate_to_agent`) | yes |

---

## 5. M82 in detail — why sleep didn't stick

**Symptom.** `go_to_sleep` worked: the conv loop terminated, the guardian went
`LISTENING → SLEEPING`. But ~69 ms later a spurious `okay_nabu` fired and
bounced the robot straight back to `IDLE` → conversation restarted. To the user
the conversation appeared to never end ("you're still awake — you're supposed to
be asleep").

**Root cause.** During a conversation the wake-word is **disarmed** (M59.7): the
stream keeps draining but frames are not routed to the detectors. On the
disarm→arm edge we rebuilt the feature generator — but each `MicroWakeWord`
detector keeps its **own probability accumulator**, and it saw no frames while
disarmed. So its state stayed frozen at the just-fired, near-threshold value
from the wake word that *started* the conversation. On re-arm it resumed from
there and crossed threshold within a block or two — an instant false wake.

**Fix.** On the disarm→arm edge, also call `reset()` on every detector, clearing
the stale accumulator. A real utterance (~0.5–1 s of audio) is then required to
fire again.

```mermaid
flowchart LR
    A[conversation active<br/>wake-word DISARMED] --> B{sleep requested}
    B --> C[conv loop terminates<br/>→ SLEEPING]
    C --> D[guardian re-arms<br/>wake-word]
    D --> E{disarm → arm edge}

    E -->|"before M82"| F[rebuild features_gen ONLY]
    F --> G["detector accumulator still<br/>frozen near threshold"]
    G --> H[["❌ ~69ms later:<br/>false okay_nabu →<br/>bounces back to IDLE"]]

    E -->|"after M82"| I[rebuild features_gen<br/><b>+ detector.reset&#40;&#41;</b>]
    I --> J["accumulator cleared to 0"]
    J --> K[["✅ stays SLEEPING<br/>until a real utterance"]]
```

Regression coverage: `tests/test_wakewords.py::`
`test_rearm_resets_detectors_so_stale_state_does_not_instant_fire` drives a
pause→resume cycle and asserts (a) `reset()` ran on the re-arm edge and (b) a
detector that would otherwise cross threshold on its first post-rearm frame does
**not** fire.
