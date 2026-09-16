# Viewport bands (phone → tablet → desktop)

The operator UI is **phone-first**. `data-viewport` on `<html>` is `phone`
(≤700px), `tablet` (701–1100), or `desktop` (>1100). See `MQ_PHONE` /
`MQ_TABLET` in `templates/base.html`.

Do not shrink the desktop layout to fit a phone. Hide extras on phone, then
**add them back** as the band grows.

## Phone — operate with a thumb

Glance is three swipe pages: **Cam → Modes → Audio** (dots at the bottom).

**Keep (big, ≥48px):**
- Wordmark `Reachy` + e-stop + settings
- Sleep / Statue / Animated / Guard
- Chat, Wake, SFX, Webcam
- Persona picker

**Drop (too many options / too small):**
- Schedule card, wake-word table, 3D pip, reset/stand
- Object Detection
- Mode essays
- Topbar diary / lab / schedule / overlays / cheatsheet
- Overview strip, site footer

Settings: one column, 48px controls, horizontal-scroll tables, no nav group labels.

## Tablet — add chrome

- Side panes return as overlays (edge expanders)
- Schedule, pose actions, object detection, wake table come back
- Lab + schedule icons return to the topbar
- Buttons can sit at 44px

## Desktop — full console

- Always-on left/right rails
- Full topbar, essays, 3D pip, schedule strip
- No swipe dots

## Screenshots

Do not commit live webcam frames (home interiors) or absolute
`/home/<user>/…` paths. Use bundled `static/mode-poses/` stills or
webcam-off captures. See `docs/DEMO.md`.

## Adding a control

1. Make it work on **phone** (or hide it with
   `html[data-viewport="phone"] … { display: none }`).
2. Show it from **tablet** up if it needs more space.
3. Desktop is the default (no extra rule).
