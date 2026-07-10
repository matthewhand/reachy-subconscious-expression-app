# STATUS

Last updated: 2026-07-10

## Live deploy
| Service | Role |
|---------|------|
| `reachy-subconscious-guardian` | Folded app: motors, conv, wake, lifecycle |
| `reachy-subconscious-webui` | Sidecar dashboard `:8082` |

Push to GitHub may require credentials (`github` remote; no `origin` configured).

## Recent milestones (2026-07-09 / 10)

### Audio stacks
- Announcement TTS **master gate default OFF** (WIP) — Settings + `tts/gate.py`
- Optional **piper / supertonic** install-uninstall from Voice tab
- **Animation audio** policy: per-primitive SFX, silent/sound pick filter, Settings page
- Dual-audio chips + `/state.audio` for operator visibility
- **Sound-at-a-glance** labels (`announce:` / `sfx:`) + three-layer strips
- Voice Phase 1: `resolve_announce_voice` + soft network prefer (gate still OFF)
- Voice Phase 2A: persona switch syncs `tts-voice.txt` (gate/engine untouched)
- **WebUI hang fix**: `/state` no longer builds full animation catalog; disk-first has_sound + prewarm thread

### Expression / catalog
- HF hub `LocalEntryNotFoundError` compat — emotion library loads again
- Express: live catalog, sound markers, real `/express/*` fire path

### Hygiene
- Centralized announce marker (`REACHY_ANNOUNCE_MARKER_FILE`)
- Ephemeral path registry + **path_for rewrite for registered IPC** (core live_contracts, motors, ambient, tts, recency, …). Stragglers remain: e.g. `/tmp/reachy-conv-alive`, glance active-detection paths
- Debt inventory (`docs/DEBT.md`); D1/D2 flock+prune fixed; D3 usage logging
- Live page slim contracts; hermetic test imports

### Behaviour tweaks
- Antenna band debounce default 3
- `hey_luna` not in default armed set

## In progress
- Voice Phase 2 residual: boot/help announce still default persona (optional)
- Optional: register remaining `/tmp` stragglers; free Pi disk (~300M avail)

## Blocked
- `git push github master` — no interactive credentials / SSH key on this host
