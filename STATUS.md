# STATUS

Last updated: 2026-08-27

## Live deploy

| Service | Role |
|---------|------|
| `reachy-subconscious-guardian` | Folded app: motors, conv, wake, lifecycle |
| `reachy-subconscious-webui` | Sidecar dashboard `:8082` |

| Git | State |
|-----|--------|
| Branch | **`fix/token-burn-27aug`** (cut from master). Token-burn tip `f2c9f88` plus local ports (hf_token refuse-sk-, catalog honesty). |
| Remote | `github` → private `matthewhand/reachy-subconscious-expression-app` |
| Auth | Working (`gh` HTTPS credential helper) |
| Tip (committed) | `37c127b` LiteLLM base_url required; `f2c9f88` HF realtime uses HF_TOKEN only. Suite ~3,798 collected — green is **on-device only**, not hermetic off-robot. |
| Working tree | Honesty + reject-sk- ports on this branch (do not merge GitHub PR #2/#3; they were review/port sources). |
| GitHub | `github/fix/token-burn-27aug` was `f2c9f88`. `github/master` is a different line. Do not merge PRs unless asked. |

## Operator WebUI (truthful IA)

| Surface | Reality |
|---------|---------|
| Home | `/glance` — Simple defaults to **kiosk** (`data-stage=kiosk` without `?stage=`) |
| Spectrum | One header chip flips Simple ↔ Full in place (`reachy-ui-density`; Full is the old Operate HUD). Settings is the gear. Diary, the notification bell and e-stop are visible at either density. |
| Hero | Camera poster on Simple kiosk (fresh `/camera/latest.jpg` when there is one) **plus** a 3D pose HUD (right rail; drag off-rail to enlarge). Spectra + Volume strip under the stream (RMS/class bands — not FFT). Full 3D in Operate / Puppet-as-stage / faceplate |
| Sleep | Sleep↔Active on the mode strip. No navbar wake toggle. Wake = physical wake words (if listening) or operator Active. Leaving Sleep stands Mini upright, looking ahead |
| Simple Guard/Puppet | Mode strip is still Sleep / Active / Guard **plus a fourth Puppet tile** (`mode-puppet`). Puppet is also a left slideout + navbar marionette. Navbar wake toggle is gone; **`dock-wake-toggle` remains** in the kiosk sensor dock. Simple kiosk hides catalog / second stream / inject-sim. |
| Hang up | Only while `conscious.alive` / session / speaking — not mere LISTENING |
| E-STOP | Always. Red only for kill. `killMotors` unchanged |
| Overview tab | **Retired** — strip in chrome only |
| Settings hub | `/settings` titled **Settings — Core** |
| Topbar thumb | Gallery latest — **can be hours stale**. Not “now”. Use `/camera/latest.jpg` after capture/look-at |
| Vision LLM | **OFF** (ships dark; no URL/model). Look-at uses YOLO-World weights on disk if present |

## Recent milestones

### 2026-10-05 — Wave to chat + boot into Statue (issue #48)
- **Boots into Statue** (new default boot mode `statue`): motors up and still, **no chat on boot**, no idle animations or idle→sleep. Camera wave detector running and wake-word armed. A wave or a wake-word greets and starts chat; when the chat ends (hang-up or the conv stops) Mini goes back to Statue. `awake` keeps the old auto-chat boot (`GET/POST /boot_mode`). The WebUI Statue pad also enters this waiting Statue.
- A person waving at the camera (wrist above shoulder, swinging side to side) while Mini is awake-idle (Statue or after a hang-up) makes Mini wave back with its greeting and start a chat — like a wake-word summon. Never in Sleep / Guard / e-stop / mid-chat.
- Settings → Behaviour → **Wave to chat** (default ON; cooldown 30 s, also after a chat ends so a goodbye wave doesn't restart it; "waves needed" 2). Read live.
- Pose pass is `yolov8n-pose` at imgsz 256 (~0.5 s/frame on the CM4): one sample every 1.5 s, back-to-back only while a hand is raised. **Needs `yolov8n-pose.pt` on disk** (`$REACHY_POSE_WEIGHTS`, repo root, `~/reachy-boot`, or `~/.cache/ultralytics`); without it the feature logs once and stays inert — no runtime download.

### 2026-08-14 — Leave Sleep looking ahead
- Exiting Sleep (Active / Guard / Puppet) stands Mini upright, facing forward (SDK home, yaw 0). Not the chin-down cradle, not the 20° wake-up roll. Avatar rises the same way.

### 2026-08-14 — Sensor strip under the stream
- Kiosk home shows Spectra (class-band energy waterfall) beside Volume (RMS timeline) under the camera. Uses `/ambient_noise/history` + `/ws/state` — no browser mic, no fake FFT.

### 2026-08-14 — Compact: one tool popup
- Under 900px, Wake-up / Puppet / Guard tools / avatar are exclusive. Sleep opens Wake-up, Guard opens guard actions, Active opens Puppet. If Puppet is already open it stays open in Sleep or Guard until you dismiss it. Mode strip stays available.

### 2026-08-14 — Every overlay is optional
- Navbar has icon toggles for modes, Puppet (left slideout), and the 3D avatar. No wake toggle. Defaults: modes / avatar on, Puppet off until you open it.

### 2026-08-14 — Wake-up, Puppet, and modes move and rescale
- Mode strip, Wake-up, and Puppet drag around the window (grab the bar / title; mode buttons and Off/On / Fire still click). Corner grip resizes; size and place persist.

### 2026-08-14 — Kiosk stream uses the window
- Camera contain-fits the full stage (left-aligned). Overlays stay window-fixed in leftover right space. No reserved rail column that cropped the frame.

### 2026-08-14 — Simple/Full chip stays put
- Density is one pill. Tap flips the label Simple ↔ Full. Full/Setup segments stay in the DOM (hidden) so testids and `?density=` still work. No expanding overlay.

### 2026-08-14 — Avatar pops large off the rail
- 3D pip stays small in the right bar. Drag it onto the stream and it wobbly-expands (~280px). Drag back to shrink. Bottom-right corner resizes. Size/place persist.

### 2026-08-14 — Draggable overlays
- 3D pip and Puppet tools can be dragged around the window (touch + mouse). Avatar orbit is off so a drag moves the card; tap the robot still fires. Positions persist in localStorage.

### 2026-08-14 — Puppet is an overlay, not a mode
- Puppet tools (key 4) open over Sleep / Active / Guard. Opening them does not change lifecycle. Fire / reset / stand enqueue; one motor owner. Sleep wakes body-only so the desire can run. Guard holds the move until patrol yields. E-stop still refuses.

### 2026-08-14 — Simple chrome sticks to the window
- Kiosk stream contain-fits the full window (left-aligned). Overlays stay `position: fixed` and sit in leftover right space. Mode + Wake-up stay vertical. No reserved column that shrinks/crops the camera.

### 2026-08-14 — 3D sleep: center then drop
- Avatar matches Mini `goto_sleep`: lerp to home (~1s), then to `SLEEP_HEAD_POSE` (head down, antennas folded, ~2s). Holds until wake. E-stop does not play this.

### 2026-08-14 — Puppet Fire queues while motors are busy
- Fire / 3D-click enqueue even during Guard or Active. The subconscious holds the move (speaks any announce immediately) and plays it when Guard/look-at releases motors. Sleep / e-stop still refuse.

### 2026-08-14 — Simple stays simple
- Default home is camera + pose pip + Sleep/Active. Guard/Puppet open a one-row strip (status + pan/sweep; Fire + reset/stand) — no catalog, no second stream. Header chip reads **Simple** and toggles to **Full** features; Settings gear is Setup.

### 2026-08-14 — 3D HUD: no label, antennas in frame, navbar toggle
- Dropped the `pose` caption. Camera target lowered so antennas sit in the pip. Topbar cube toggles the overlay (`reachy-r3d-hud`, default on). Puppet full-stage 3D is unchanged.

### 2026-08-14 — Simple Guard / Puppet tool docks
- Clicking Guard or Puppet in Simple unhides the live controls in a frosted dock (Guard: stream, ENGAGED, pan, sweep/hold, head pitch. Puppet: TTS, catalog, Fire, reset/stand). Gallery, notify-gestures, and inject-sim stay hidden. Sleep/Active stay one-control.

### 2026-08-14 — Simple kiosk live 3D HUD
- Ultra-simple home keeps the camera poster as the stage and boots `#reachy-3d` as a translucent pose HUD (top-left pip). Puppet / Operate / faceplate stay full-viewport. E-STOP / density / Wake-up unchanged.

### 2026-08-14 — look-at one-shot + kiosk camera + conv restart
- `POST /look_at {"query":"robot tank"}` writes `look_at:<query>`; guardian captures a live frame, open-vocab locates (YOLO-World / person Haar→YOLO / optional vision-LLM box), then `look_at_image` + small clamped body pan. Guard engaged → patrol contract, no second driver. E-STOP wins. Honest `{ok:false, reason}` if nothing found / sleeping / no frame.
- `GET /look_at`, `GET /camera/latest.jpg`, `POST /camera/capture` (frame only, no motors).
- Simple kiosk poster prefers a **fresh** camera frame over `/guard/latest_capture` (hours-stale gallery).
- `InProcessConsciousHook.start()` restarts a thread that is alive but has no conv-alive heartbeat (the previous `/wake conversation=true` no-op). Vendor `run()` returning after a failed session.update now retries.
- Antenna deadband (`bf33875`) is **in git** and is live on this host (guardian was restarted after leave-Sleep look-ahead).

### 2026-08-13 — WebUI makeover on `feat/webui-makeover`
- `6c85526` Simple / Operate / Setup density
- `087cd33` + `f816054` Sleep Wake-up Off/On; POST `/sleep` must not force listening on
- `bf33875` Antenna XL330 hunting: 0.08 rad deadband, 5s in-flight / 20s hold
- `c0211f8` `?stage=faceplate|cockpit|kiosk`
- `3fa4c2e` Simple with no `?stage=` ⇒ `data-stage=kiosk`
- `a0d660f` Kiosk refine: camera poster if 3D isn’t a real frame, Hang up only in-call, density 44px LEDs, hide Home on Simple

### Earlier
- `c2787e6` topbar LIVE badge; `reachy-boot` glance-first USER_GUIDE + recaptures (`9b63410`)

## In progress / not claimed done

| Item | Status |
|------|--------|
| Voice Phase 3 (chat/announce parity) | **WIP banner stays** |
| Conversation actually speaking | HF realtime session.update has been aborting startup; hook now retries/restarts. LiteLLM classify is **401** (invalid proxy token). Transcript stays empty until a session is live |
| Vision LLM deep-pass | **OFF** — look-at does not require it |
| `wake_word_armed` while LISTENING | **By design** — wake-word is Sleep-only. Not a leftover deaf-toggle bug |
| `/guard/latest_capture` | Gallery; can be hours stale. Not “now” |
| WebUI makeover publish | **Not pushed.** Don’t wow-publish yet |
| USER_GUIDE full prose rewrite | Banner + glance-first sweep done 2026-08-13 |

## Blocked

GitHub still behind. **Not pushed** (Matthew did not ask).

## Docs operators should trust first

1. This file (`STATUS.md`)
2. `docs/WEBUI_MAKEOVER.md` — spike log (now includes look-at + live camera)
3. `docs/UAT_PLAN.md` — acceptance matrix
4. `docs/OPERATIONAL_MODES.md` / `docs/STATE_MACHINE.md`
5. External `reachy-boot/USER_GUIDE.md` — glance-first banner; remaining workflow prose may still mix old Live-tab IA
6. App `README.md` — publish-facing; glance-first + look-at; still reads as if conversation is live (it is **not** reliably speaking). Branch line may lag this working tree
7. `docs/WEBUI_MAKEOVER.md` — spike **log**. Early spikes are historical (3D was Puppet-only; pip was top-left). Current kiosk is the later sections + this STATUS file
