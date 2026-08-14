# WebUI makeover spike (started on `feat/webui-makeover`)

Squash-merged to local **`master`** as `1fa6ba0`. Later kiosk/overlay work is uncommitted on that tree. **Not pushed.**

This file is a **spike log**. Early sections are historical. Current operator truth is `STATUS.md`.

Investigation branch. First pass was **visual only** — look-at, Wake-up toggle, seek, and later kiosk/overlay behaviour landed after that.

## Why

Glance (home) is an operator spreadsheet under a dense HUD. The robot is not the hero. Settings/Voice/Skills can stay dense admin; **home has to wow**.

## Spike goals (in order)

1. **Glance as a stage** — Sleep / Active / Guard / Puppet as a cinematic switcher; live 3D or camera as hero; wake-word table becomes a drawer, not the landing.
2. **One topbar** — LIVE, room, persona, volume, e-stop. Shortcut cheatsheet behind `?`. No duplicate sleeping chips.
3. **One color language** — warm ember = alive, cool = sleep, red = e-stop only.
4. **Copy diet** — no API-only / not-rendered / WIP / `skills/<name>.md` on product chrome.
5. **Product identity** — header reads like `Reachy · Luna · sleeping`, not `v0.0.1` lab title.

## Out of scope for this branch until the spike looks right

- Voice Phase 3
- README publish rewrite (follow-up)
- Pushing to Hugging Face / GitHub (not until Matthew asks)

Look-at (`POST /look_at`) and the Sleep Wake-up toggle **are** behaviour changes that landed on this branch after the visual-only spikes.

## Verify

Recapture glance / signals / settings against live `:8082` with LIVE badge. Glance should show the robot first, chrome second.

## Spike 1 landed (visual only)

- Header identity: `Reachy · {persona} · {state}` (v0.0.1 is sr-only).
- Shortcut cheatsheet behind `?` (`data-testid="topbar-hotkey-legend"` kept).
- Glance mode tabs larger / ember-active; wake-word table visually demoted (still in Sleep panel, not moved).
- Robot 3D **not** moved — still Puppet-only (`#reachy-3d`).

### Recapture

Glance / signals / settings on live `:8082` with LIVE badge. Confirm e-stop, Alpine mode keys 1–4, and wake-word pad testids still work. Glance should read robot identity in the header; mode pad should feel like a switcher; wake table should not dominate Sleep.


## Spike 2 landed (navbar HUD)

One ~60px hardware-console row with three islands:

- **Identity** — `Reachy` in ember, `{persona} · {state}` as quieter meta, 8px live LED (`topbar-ws-status` kept). No `v0.0.1`.
- **Sound** — Announce / Voice / SFX / volume in one frosted cluster; shorter slider.
- **Safety** — icon-only notifs / hangup / diary / settings / `?`, room as a tiny LED, hardware **E-STOP** (`topbar-terminate-motors` + `killMotors` unchanged).

`.live-state` duplicate Luna/sleeping chips collapsed; `?` cheatsheet moved into the safety cluster (`topbar-hotkey-legend` kept). Overview strip is a hint line. Settings mega-nav is a quieter wrap row (links + testids kept). Robot 3D still not moved.

### Recapture

`/glance` viewport (wait for LIVE) and `/glance` with cheatsheet open → `/tmp/makeover-navbar/*.png`.

## Spike 3 landed (glance copy diet)

Active / Sleep / Guard **body copy** now matches the quiet HUD. Instructional paragraphs cut to one short line per panel. Chips (listening / Luna / guard) and Hang up / persona controls stay; the essays around them are gone.

- Status strip idle text is `modeStatusStrip()` (`Sleep · now`) — no more `de-energizes motors · ends chat · wake-word only` concatenation. Errors / switching still use `unifiedStatus()` (testid kept).
- Sleep: blurb is `Motors at rest. Wake words below.` Wake-word table stays visible (not in a closed `<details>`). Route legend keeps `Not every word opens chat` + Guard toggle. Footer lecture (thresholds / engine / Settings → Wake words) removed — Full settings link remains in the pad header.
- Active: blurb is `Conversation lives here.` Hint + empty-state essays clipped (testids kept). Hang up + persona picker stay.
- Guard: blurb is `Patrol. Stream while ENGAGED.` Standby / stream-waiting copy shortened.
- Puppet tools pad + `#reachy-3d` + e-stop untouched.

### Recapture

Viewport (wait LIVE): `/glance?mode=active` → `/tmp/makeover-afternoon/glance.png`; `/glance?mode=sleep` → `/tmp/makeover-afternoon/glance-sleep.png`; `/settings` → `/tmp/makeover-afternoon/settings.png`. Skip puppet full-page (3D timeout).

## Spike 4 landed (settings subnav)

Settings mega-nav is quieter than the HUD islands: 8px group labels (CORE / IDENTITY & MODELS / EXTEND & INTEGRATIONS), muted 11px links, ember underline on active. Groups wrap in `.nav-group` (links + testids kept). Core start-here essay clipped to three links.

### Recapture

Viewport (wait LIVE): `/settings` → `/tmp/makeover-afternoon/settings.png`; `/glance` → `/tmp/makeover-afternoon/glance.png`.

## Spike 5 landed (Simple / Operate / Setup)

Home is a **spectrum**, not one density. A single header chip (`data-testid="ui-density"` / `ui-density-simple`) flips Simple ↔ Full in place and persists `reachy-ui-density` in localStorage (`simple` | `operate` | `setup`). Hidden Full/Setup buttons keep the old testids. New visitors default to **Simple**. `?density=operate` overrides for Playwright / e2e.

- **Simple** — identity, live LED, E-STOP, four mode tiles, status line, one primary action. Operator chrome (sound island, bell, hangup, diary, settings gear, wake-word table, service routes, camera thumb, cheatsheet) stays in the DOM and is hidden with `body[data-ui-density="simple"]` CSS.
- **Operate** — today’s makeover HUD (sound, notifs, wake table on Sleep, routes).
- **Setup** — jumps to `/settings`. Spectrum stays in the HUD so you can return.

E-STOP, `killMotors`, `#reachy-3d`, and WS `init()` are unchanged.

### Recapture

Viewport 1280×900, wait LIVE: `/glance?density=simple` → `/tmp/makeover-spectrum/simple.png`; `/glance?density=operate` → `operate.png`; `/settings?density=setup` → `setup.png`.

## Sleep wake-up toggle (deaf overnight)

Simple Sleep now shows a prominent **Wake-up Off | On** control (`data-testid="sleep-wakeup-toggle"`) that POSTs `/listening`. Off = stay asleep: no wake word, no night greet, no night noise. The per-word wake table stays Operate-only (still hidden in Simple via `sleep-wake-pad`). Turning Off does not wipe the armed list; turning On restores it from GET if the pad is empty. POST `/sleep` does not force listening on — overnight deaf is the toggle, not a side effect of Sleep.

## Spike 6 landed (Simple glance 3D stage)

Home hero is **`#reachy-3d`**, not a camera still or a glyph pad. **Simple
defaults to kiosk** (`data-stage="kiosk"`) with no query. `?stage=faceplate|cockpit|kiosk`
remain optional overrides. Operate/Setup stay their denser layouts unless the
query is set.

- **faceplate** — full-bleed live 3D under the HUD; four mode tiles as a chin
  bezel; Wake-up / Hang up as a hardware rocker on the plate.
- **cockpit** — 3D left ~65%; right rail is tiles + status + one action.
- **kiosk** (Simple default) — camera poster as the stage, **live 3D pose as a
  translucent HUD pip** (right rail; drag off-rail to enlarge). Sleep↔Active
  switch, Guard/Puppet, Settings gear. Hang up only while a call is live.
  **Guard** opens a frosted pan/sweep dock. **Puppet is an overlay**, not a
  lifecycle; Simple hides catalog / second stream. No Home icon, no
  ACTIVE·NOW / NOW stickers, no hover-reveal of Operate chrome. Spectra +
  Volume sit under the stream (RMS/class — not FFT).

Canvas moved out of Puppet `x-show` (still one `#reachy-3d`) so the hero can
lay out while Sleep/Active/Guard are showing. Without a stage (Operate/Setup),
CSS keeps it Puppet-column only. E-STOP, `killMotors`, density spectrum, and
Sleep Wake-up toggle stay in the DOM.

### Recapture

Viewport 1280x900, wait LIVE: `/glance?density=simple` (default kiosk, Active)
-> `/tmp/makeover-spectrum/simple-kiosk-refined.png`. Do not wait on URDF —
the camera poster is the shot if WebGL is dead. Overrides:
`/glance?density=simple&stage=faceplate|cockpit|kiosk`
-> `/tmp/makeover-spectrum/stage-{faceplate,cockpit,kiosk}.png`.

## Look-at + live camera (2026-08-14)

Not visual-only. Sidecar never drives motors.

- `POST /look_at` `{"query":"robot tank"}` (or `label`) → guardian verb `look_at:<query>`.
  Current frame first, then a **seek**: nod down (floor toys) and sweep body yaw,
  detect at each stop, then `look_at_image` + clamped pan. Guard engaged →
  patrol contract. Honest `{ok:false, reason}` if the room sweep misses.
- `GET /look_at`, `GET /camera/latest.jpg`, `POST /camera/capture` (no motors).
- Simple kiosk poster prefers a **fresh** `/camera/latest.jpg` over `/guard/latest_capture`
  (gallery, often hours stale). `/guard/latest_capture` is still not “now”.
- Recapture 1280×900: `/glance?density=simple` → `/tmp/makeover-spectrum/simple.png`
  after a capture so the hero is a live still, not the connecting overlay.
