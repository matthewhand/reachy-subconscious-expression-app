# Lab → core UI promotion

`/lab` is the sandbox for reimagined operator surfaces. Production Glance
stays the kiosk home. A lab page graduates only when operators have kicked
the tires and the live-wiring is honest.

## The four experiments

| Slug | Primitive | Status | Core home if graduated |
|------|-----------|--------|------------------------|
| **Deck** | Mission-control tiles | lab (partial live) | Would replace / sit beside Glance's mode pad |
| **Rhythm** | 24-hour timeline | **graduated** | [`/schedule`](../reachy_subconscious_expression_app/webui/templates/schedule.html) — topbar calendar + Modes rail |
| **Mood Pad** | Valence × arousal pad | lab (live-wired) | Puppet / Express — compose then fire a primitive |
| **Copilot** | Natural-language change cards | lab (live-wired) | Settings — apply diffs to the real registry |

Rhythm is the worked example. `/lab/rhythm` remains as a sandbox; the
operator-facing editor is `/schedule`.

## Graduation checklist

Do these in order. Skip a step and the lab copy starts lying.

1. **Prototype in `/lab/<slug>`** with lab chrome, simulated data, and
   `data-testid`s. Keep it off the production nav (flask icon in the topbar
   is the only door).
2. **Wire one live FAMILY endpoint** behind an explicit **Apply** /
   **Play on robot** control. Failures must show; never pretend a 500 was a
   save. Rhythm's first live wire was `POST /night_volume`.
3. **Extract reusable JS/CSS** to `webui/static/` if Glance or Settings will
   embed the same widget (`schedule.js` / `schedule.css` for Rhythm).
4. **Add a production route** that uses **production chrome** (`base.html`),
   not `lab/_base.html`. See `webui/routers/schedule.py`.
5. **Deep-link from Glance** — a topbar icon, a Modes-rail card, or a pad
   toggle. Operators must be able to open it without knowing `/lab`.
6. **Contract tests**
   - `/lab/<slug>` still 200s with lab chrome
   - the core route 200s with production chrome
   - Glance HTML contains the deep-link testid
7. **Mark the catalog** `status=graduated` with `core_route`. The lab page
   keeps a banner: *this is the sandbox; the real one is over there.*
8. **Do not delete the lab copy** in the same change. Operators comparing
   sandbox vs core need both until the next cleanup.

## What does *not* graduate

- Lab HUD chrome (fake Ann/Voice/SFX ticks, Sleep/Active lifecycle that
  ignores Statue/Animated).
- Heuristic / simulated matchers (Copilot's local intent parser) until they
  call a real LLM or the settings registry.
- Anything that writes motors or config without an Apply confirmation.

## How to pick the next graduate

Use it for a week on the robot. The winner is the page you open instead of
the form it would replace.

- Prefer **Deck** if Glance's camera-first stage is too cinematic and you
  want a tile console.
- Prefer **Mood Pad** if Puppet's emotion grid is too much of a list.
- Prefer **Copilot** if Settings forms are the thing you avoid.

When you pick one, follow the checklist above. Update `EXPERIMENTS` in
`webui/routers/lab.py` and the Lab index cards in the same PR.
