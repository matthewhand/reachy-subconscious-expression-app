# STATUS

Last updated: 2026-07-29

## Live deploy

| Service | Role |
|---------|------|
| `reachy-subconscious-guardian` | Folded app: motors, conv, wake, lifecycle |
| `reachy-subconscious-webui` | Sidecar dashboard `:8082` |

| Git | State |
|-----|--------|
| Branch | `master` |
| Remote | `github` → private `matthewhand/reachy-subconscious-expression-app` |
| Auth | Working (`gh` HTTPS credential helper) |
| Tip (this host) | See `git log -1` — honesty pass `b6d62d0` and any follow-up docs commits |

## Operator WebUI (truthful IA)

| Surface | Reality |
|---------|---------|
| Home | `/glance` — Operating Mode pad (Sleep / Active / Guard / Puppet) |
| Overview tab | **Retired** — strip in chrome only (`/overview` redirects) |
| Guard / Motors / Express as Live tabs | **Retired** — Guard & Puppet live under mode pad; express on Puppet |
| Settings hub | `/settings` titled **Settings — Core** (not “Behaviour only”) |
| Settings sub-nav | Core · Signals · Identity · Voice · Extend… |
| Signals | Slim **monitoring**: ambient, auto-quiet history, ambient chart, motor line — **not** a full control surface |
| 2D HUD on Signals | **Not rendered** — Settings → Display toggle is reserved/dead UI (default on, no live effect) |
| Ambient class thresholds | **API only** (`GET/POST /ambient_noise/thresholds`) — no WebUI editor |
| Announcement TTS | Master gate **default OFF** (WIP) — Settings + `tts/gate.py` |
| Quiet + critical | Critical still **drains** during quiet; **spoken** only if Announcement TTS is on |

## Recent milestones

### 2026-07-29 — screenshot-iterate honesty pass
- Workflow: `.grok/workflows/ui-screenshot-iterate.rhai` (multi-lens screenshot → verify → TDD → skeptic)
- Report: `docs/UI_SCREENSHOT_ITERATE_LATEST.md`
- Glance: no NOW/Awake for `unknown`/offline; shared lifecycle truth with overview strip
- Signals: mic-suppressed ambient label; motor never prints `None`; invalid 6 h chart pill removed; honest blurb
- Settings: quiet/TTS honesty; night dimmed only when applied; guard_express help; Core hub title; mobile touch fonts
- Tests: `tests/webui/test_glance_lifecycle_honesty.py`, `test_signals_*`, ambient chart pills, settings honesty extensions

### Earlier (2026-07-09 / 10)
- Announcement TTS master gate default OFF; animation audio policy; dual-audio chrome
- Voice unification Phase 1–2 (`docs/VOICE_UNIFICATION.md`); Phase 3 not claimed
- Ephemeral path registry; debt inventory D1–D3 substrate

## In progress / not claimed done

| Item | Status |
|------|--------|
| Voice Phase 3 (chat/announce parity) | **WIP banner stays** until criteria in `VOICE_UNIFICATION.md` |
| D3 Hermes tool consolidate | Wait for live `agent-tool-usage.json` counts |
| USER_GUIDE (`reachy-boot`) full IA rewrite | **Stale** vs glance-first UI — banner / selective honesty only unless rewritten |
| Per-toggle Playwright + guide claim matrix | **Not built** — capture is one PNG per tab |
| 2D HUD product decision | Remove dead toggle **or** re-wire to Signals |

## Blocked

_None for git push on this host (resolved 2026-07-29)._

## Docs operators should trust first

1. This file (`STATUS.md`)
2. `docs/UAT_PLAN.md` — acceptance matrix
3. `docs/OPERATIONAL_MODES.md` / `docs/STATE_MACHINE.md` — runtime model
4. `docs/UI_SCREENSHOT_ITERATE_LATEST.md` — latest UI honesty iteration
5. External `reachy-boot/USER_GUIDE.md` — **may lag** glance IA; treat screenshots as historical unless recaptured
