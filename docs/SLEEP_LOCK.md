# Sleep lock — stay asleep until a deliberate wake

Branch `feat/wave-to-chat` (PR #49). Once Reachy goes to Sleep it stays asleep: wake-words and
waves are logged but ignored, and nothing in-process (urgent notify, idle /
Statue reconcile, reset-head, chat volume re-assert) can leave Sleep or
energise the motors. Only a deliberate wake clears the lock.

## Behaviour

| Event | Locked Sleep |
|---|---|
| User Sleep (WebUI `/sleep`, `sleep` verb, conversation sleep tool) | lock set (persists across reboots) |
| Idle auto-sleep, boot-into-sleep (issue #59) | **no lock** by default — the wake word wakes it (`REACHY_SLEEP_LOCK_SCOPE=all` → every sleep locks, the old default) |
| Wake-word (any route: chat, idle, help, guard) | logged + ledgered, ignored |
| Wave | ignored (wave detector is ineligible while asleep anyway) |
| Urgent notification | stays queued, spoken after the next deliberate wake |
| `simulate_wake:<model>` | ignored |
| Guardian restart | boots straight into SLEEPING; the subconscious (motor owner) is not spawned, and torque is forced off (issue #58) |
| **WebUI Wake / Active, `POST /wake`, `wake` verb (incl. `wake:no_conv`, `wake:statue`)** | **clears the lock and wakes** |
| WebUI Guard (enter_guard) | clears the lock and enters Guard |
| `simulate_wake:<model>,force` | clears the lock, then runs the wake path |
| `sleep_unlock` verb | clears the lock, stays asleep (wake-words work again) |

The lock is a small JSON file in the XDG state dir (`sleep-lock`, override
with `REACHY_SLEEP_LOCK_FILE`); presence = locked. It is published as
`sleep_locked` in the guardian state file, WebUI `/state` + WS
(`guardian.sleep_locked`), and as a badge on the `/glance` Sleep panel.

## Speaker amp

On Sleep the amp control (`PCM,1`, override `REACHY_AMP_CONTROL`, `none`
disables) is dropped to `REACHY_SLEEP_AMP_PCT` (default 0 = 0% + mute) and its
previous level is remembered (`amp-pre-sleep` state file). A genuine wake or
chat entry restores it (refused while the sleep lock holds). Night-volume and
the chat re-assert loop only move `PCM`, and night-volume runs inside the
subconscious, which is torn down while asleep.

## Knobs

| Env | Default | Meaning |
|---|---|---|
| `REACHY_SLEEP_LOCK` | `on` | `off` disables the lock entirely (an existing lock file is ignored) |
| `REACHY_SLEEP_LOCK_SCOPE` | `explicit` | only operator/user sleeps lock (issue #59); `all`: every sleep locks |
| `REACHY_SLEEP_LOCK_PAUSE_LISTENER` | `off` | `on`: pause wake-word detectors while locked (saves CPU; ignored detections are then not logged) |
| `REACHY_AMP_CONTROL` | `PCM,1` | amp control; `none` disables the amp handling |
| `REACHY_SLEEP_AMP_PCT` | `0` | amp level while asleep (0 also mutes) |
| `REACHY_WAKE_AMP_PCT` | `100` | restore level when no pre-sleep level was saved |
| `REACHY_SLEEP_LOCK_BOOT_ANIMATE` | `1` | locked boot with daemon motors enabled: `goto_sleep` (head lowers gently) before disabling; `0` just disables |
| `REACHY_ESTOP_PERSIST` | `on` | persist the `kill_motors` e-stop latch across restarts/reboots; `off` ignores the file |
| `REACHY_ESTOP_LATCH_FILE` | XDG `motor-estop` | e-stop latch path override |
| `REACHY_DAEMON_MOTORS_URL` | `http://localhost:8000` | daemon motor-mode API base; `off` disables the cross-check |

## Reboot: torque off on a locked boot (issue #58)

The Reachy Mini daemon energises the motors on its own start
(`wake_up_on_start`) unless launched with `--no-wake-up-on-start`. A locked
guardian (re)start therefore asks the daemon for its motor mode and:

- `disabled` → leaves the motors alone (no `goto_sleep`, which would
  re-energise) and publishes rest;
- `enabled` → `goto_sleep` (unless the e-stop is latched or
  `REACHY_SLEEP_LOCK_BOOT_ANIMATE=0`) then disables torque;
- verifies the daemon reports `disabled` (one retry, then the daemon's own
  `set_mode/disabled`).

The operator e-stop (`kill_motors`) is persisted next to the lock file and
restored on start; only `enable_motors` clears it. The WebUI reports
`motors_at_rest: null` (unknown) rather than guessing when neither the daemon
nor a live motor-state record can say.

Recommended ops setting: run the daemon with `--no-wake-up-on-start` (a
systemd drop-in overriding `ExecStart`) so a reboot never energises the motors
in the first place; the guardian energises them on a deliberate wake.

## Unlocked boot: listen with the motors off (issue #59)

With no lock set and the daemon started `--no-wake-up-on-start` (motors
`disabled`), a Statue or Sleep/disabled boot starts the subconscious
**resting**: no `enable_motors`, no `wake_up`, no boot flick. Statue waits for
a wave or wake word; the wake word / wave energises the motors and stands
Reachy up into chat; after the chat it returns to Statue, which rests after
`REACHY_STATUE_REST_S`. A Sleep boot goes to SLEEPING without energising and
the wake word wakes it. A daemon that energised on start (no drop-in) keeps
the old boot behaviour. A persisted e-stop always wins.

## Waking deliberately

- WebUI: tap **Active** (or Statue / Puppet / Guard) on the Operating Mode page.
- HTTP: `POST /wake` (form `conversation=false` for a body-only wake).
- Control channel: append `wake` (or `sleep_unlock` to unlock without waking)
  to the guardian request file.

## Voice: plain sleep by default, lock on request, release by voice (issue #62)

The lock is **opt-in for voice**. The conversation `go_to_sleep` tool writes
`sleep:plain` (no lock: motors off, still listening, the wake word wakes it; a
sustained noise brings it to a rested Statue, see `docs/NOISE_WAKE.md`). It
writes `sleep:lock` only when the user explicitly asks ("lock sleep", "don't
wake until I say"). The WebUI Sleep button (bare `sleep` verb) still locks.

A locked Reachy can be released **by voice from its own mic**, no web UI:
say a wake word, then within a few seconds:

* "unlock sleep" / "release the lock" -> lock cleared, stays asleep (the wake
  word works again).
* "wake up for real" -> deliberate wake into chat (clears the lock).

While locked, a wake-word detection opens one short listen window: the next few
seconds of mic audio are held **in memory only**, ended by a pause after speech
or a hard cap, transcribed on-board (no network) and dropped. Nothing is
written to disk and the transcript is not logged, only the decision. Unmatched
speech is ignored and the lock stays.

| Env | Default | Meaning |
|---|---|---|
| `REACHY_VOICE_RELEASE` | `on` | `off` restores the old "ignore" behaviour |
| `REACHY_VOICE_RELEASE_MAX_S` | 7 | window cap |
| `REACHY_VOICE_RELEASE_SILENCE_S` | 1.0 | pause after speech that ends the window |
| `REACHY_VOICE_RELEASE_MIN_RMS` | 0.012 | level that counts as speech |

Reachy stays silent while asleep, so a voice unlock gives no spoken
confirmation; the web UI header/Sleep panel drop the lock notice, and the wake
word works again.

## Operator timed sleep

Use the existing family control token to send JSON to POST /sleep/timed.
A four-hour request uses {"duration_s": 14400}. The duration must be a
whole number of seconds from 1 through 86400. The response is HTTP 202
with status "queued". Glance shows remaining time only after the guardian
reports fresh, locked SLEEPING state. The same value is available in
/state as guardian.timed_sleep_remaining_s.

The guardian writes the timed lease before running its normal sleep
transition. A later timed request replaces the previous timer. The timed
lease is independent of the normal quiet-hours lock. Ambient wake words,
waves and sustained noise respect it. A deliberate wake or sleep unlock
clears it through the existing control policy. The e-stop remains latched
until the separate enable-motors action.

The lease uses elapsed boot time within a Linux boot, including suspend.
A guardian restart keeps the same deadline. After a reboot it recovers
from the stored UTC deadline, capped at the remaining duration carried in
the record, then returns to the elapsed boot clock. An incorrect wall
clock at reboot can affect how much time remains. An unreadable lease
stays locked until deliberate intervention.

Expiry drops the timed lease while leaving the lifecycle asleep. It
preserves any ordinary lock. In scheduled scope it establishes the
quiet-hours lock first if the window is active. It does not start a conversation or
energize motors. If the deadline passed while the guardian was down, the
first restart with that lease goes through the sleep-lock boot path.

For a separately approved physical acceptance, verify timed sleep from
daytime and across a quiet-hours boundary with injection disabled. Observe
guard and conversation teardown, speaker silence, independent torque-off
evidence, wake-word handling, restart recovery and the countdown on the
operator's phone and desktop. Use a deliberate unlock to clear the lease
without waking. Before rolling back the software, clear an active lease
while the guardian is still running this version and verify the existing
quiet-hours policy and motor state. A rollback must preserve the operator
e-stop latch and use the normal approved deployment procedure.
