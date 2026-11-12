# Configure Reachy by voice (issue #65)

The web UI is optional. These are the things Reachy changes when you ask, what
it says back, and where it keeps them.

| Say | Tool | Effect |
|---|---|---|
| "take a break", "go stand still", "rest but keep an eye out" | `set_mode(statue_rest)` | motors-off Statue rest with head peek (`statue_rest` verb). Conversation ends after the spoken confirmation. |
| "go to sleep", "nap time" | `set_mode(sleep)` or `go_to_sleep` | plain Sleep: motors off, still listening, no lock. `go_to_sleep` is a thin alias. |
| "lock sleep" / "don't wake until I say" | `set_mode(sleep_lock)` or `go_to_sleep(lock=true)` | sleeps and sets the sleep lock |
| "what mode are you in?" | `get_mode` (also in `report_settings`) | read-only: chat / statue / statue_rest / sleep / sleep_lock / guard / estop |
| (wake word) then "unlock sleep" | voice release (#62) / `unlock_sleep` | clears the lock, stays asleep |
| (wake word) then "wake up for real" | voice release (#62) | clears the lock and wakes into chat |
| "rest your motors after 2 minutes" | `set_idle_rest_time` | seconds idle in Statue before torque off (5 s - 1 h) |
| "go to sleep after 10 minutes idle" | `set_idle_sleep_time` | idle seconds before auto-Sleep (1 min - 24 h) |
| "turn noise wake off" / "make noise wake more sensitive" | `set_noise_wake` | noise-to-Statue on/off, sensitivity low/normal/high |
| "stop listening for wake words" | `set_wake_listening(false)` | wake words off; the ONLY off that survives a reboot; Reachy says so aloud |
| "listen for wake words again" | `set_wake_listening(true)` | back on |
| "only listen for okay nabu" | `set_wake_words` | armed wake-word list (default `okay_nabu`; also `REACHY_WAKE_WORDS`) |
| "set your volume to 40 percent" | `set_volume_preference` | applied now and restored on every wake (5-100) |
| "stay fully local" / "use only the home LAN" / "allow remote models" | `set_processing_scope` | `device` / `lan` / `cloud` — where speech and chat may run (default `cloud`) |
| "turn it down a bit", "mute sound effects" | `audio_control` (existing) | temporary volume / SFX |
| "be quiet" | `silence` (existing) | mute until the next wake word |
| "what are your settings?" | `report_settings` | reads all of the above back |

Every change is validated and clamped, then confirmed aloud.

Mode switches (`set_mode`) are chosen by the conversation model from an enum
(`statue_rest`, `sleep`, `sleep_lock`). There is no phrase list or regex in
code — free wording maps through the tool description. `go_to_sleep` stays as
a thin alias of `set_mode(sleep)` / `set_mode(sleep_lock)`. Under sleep lock
or e-stop the tool refuses with a spoken reason and writes nothing. After the
spoken confirmation the guardian ends the conversation, then applies the verb
(the same `statue_rest` / `sleep:plain` / `sleep:lock` path the WebUI uses).

## Where it is stored

`user-settings.json` in the robot's state directory (`REACHY_USER_SETTINGS_FILE`
overrides). Not `.env`, not in the repo. Wake-word listening lives in the
`listening` state file (`off:voice` marks a voice-owned off); the sleep lock in
`sleep-lock`.

## Allow-list (the complete voice-reachable surface)

`statue_rest_s`, `idle_sleep_s`, `noise_wake_enabled`, `noise_wake_sensitivity`,
`volume_pct`, `wake_words`, `processing_scope` — plus wake-word listening and
the sleep lock via their own state files, and the live mode tools
`set_mode` / `get_mode` (not persisted settings). Default armed wake word is
`okay_nabu` only (issue #111); `REACHY_WAKE_WORDS` (or legacy
`REACHY_WAKE_MODELS`) and the Wake Words tab still add more.
`processing_scope` is a policy enum (`device` / `lan` / `cloud`), not a URL
or credential. Anything else is refused. There are **no** voice tools or
settings keys for credentials, API keys, Wi-Fi, or host URLs, and a
hand-edited settings file is re-validated on every read.

## Not covered

* Voice/persona presets: no presets mechanism exists beyond one persona per wake
  word, so there is nothing to select by voice yet.
* Barge-in knobs (`docs/BARGE_IN.md`) stay env-only for now.
* Motors-off Statue peek pose (`statue_peek_*` / `REACHY_STATUE_PEEK_*`) is
  file- and env-tunable (issue #89); no voice tool yet.
* While asleep Reachy has no conversation, so settings tools run in a chat
  ("okay nabu, ..."); the only asleep-time voice commands are the lock releases.
