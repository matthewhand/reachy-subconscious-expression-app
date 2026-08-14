# STATUS

Last updated: 2026-08-14

## Live deploy

| Service | Role |
|---------|------|
| `reachy-subconscious-guardian` | Folded app: motors, conv, wake, lifecycle |
| `reachy-subconscious-webui` | Sidecar dashboard `:8082` |

| Git | State |
|-----|--------|
| Branch | **`feat/webui-makeover`** (stay here — do not switch to `master`) |
| Remote | `github` → private `matthewhand/reachy-subconscious-expression-app` |
| Auth | Working (`gh` HTTPS credential helper) |
| Tip (this host, makeover) | look-at one-shot + kiosk live camera + conv zombie restart (after `a0d660f`) |
| Local `master` | `9d6bad2` docs(status): 2026-08-13 live badge, glance-first guide, makeover next |
| GitHub | **Not pushed.** `github/master` still `6b8ee64`. Makeover branch is local-only. |

## Operator WebUI (truthful IA)

| Surface | Reality |
|---------|---------|
| Home | `/glance` — Simple defaults to **kiosk** (`data-stage=kiosk` without `?stage=`) |
| Spectrum | Simple \| Operate \| Setup (`reachy-ui-density`, default simple) |
| Hero | Camera poster on Simple kiosk (live `/camera/latest.jpg` when a frame is fresh); 3D is Operate/Puppet/faceplate |
| Sleep | One Sleep↔Active control; **Wake-up Off/On** (`sleep-wakeup-toggle`). Off = no wake word / no mic |
| Hang up | Only while `conscious.alive` / session / speaking — not mere LISTENING |
| E-STOP | Always. Red only for kill. `killMotors` unchanged |
| Overview tab | **Retired** — strip in chrome only |
| Settings hub | `/settings` titled **Settings — Core** |
| Topbar thumb | Gallery latest — **can be hours stale**. Not “now”. Use `/camera/latest.jpg` after capture/look-at |
| Vision LLM | **OFF** (ships dark; no URL/model). Look-at uses YOLO-World weights on disk if present |

## Recent milestones

### 2026-08-14 — look-at one-shot + kiosk camera + conv restart
- `POST /look_at {"query":"robot tank"}` writes `look_at:<query>`; guardian captures a live frame, open-vocab locates (YOLO-World / person Haar→YOLO / optional vision-LLM box), then `look_at_image` + small clamped body pan. Guard engaged → patrol contract, no second driver. E-STOP wins. Honest `{ok:false, reason}` if nothing found / sleeping / no frame.
- `GET /look_at`, `GET /camera/latest.jpg`, `POST /camera/capture` (frame only, no motors).
- Simple kiosk poster prefers a **fresh** camera frame over `/guard/latest_capture` (hours-stale gallery).
- `InProcessConsciousHook.start()` restarts a thread that is alive but has no conv-alive heartbeat (the previous `/wake conversation=true` no-op). Vendor `run()` returning after a failed session.update now retries.
- Antenna deadband (`bf33875`) is **in git**; it is only live after a guardian restart.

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
5. External `reachy-boot/USER_GUIDE.md` — glance-first; remaining workflow prose may still mix old Live-tab IA
6. App `README.md` — publish-facing; glance-first; not yet looking-at-published
