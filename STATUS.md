# STATUS

Last updated: 2026-07-09

## Live deploy
| Service | Role |
|---------|------|
| `reachy-subconscious-guardian` | Folded app: motors, conv, wake, lifecycle |
| `reachy-subconscious-webui` | Sidecar dashboard `:8082` |

Push to GitHub may require credentials (`github` remote; no `origin` configured).

## Recent milestones (2026-07-09)

### Audio stacks
- Announcement TTS **master gate default OFF** (WIP) — Settings + `tts/gate.py`
- Optional **piper / supertonic** install-uninstall from Voice tab
- **Animation audio** policy: per-primitive SFX, silent/sound pick filter, Settings page
- Dual-audio chips + `/state.audio` for operator visibility

### Expression / catalog
- HF hub `LocalEntryNotFoundError` compat — emotion library loads again
- Express: live catalog, sound markers, real `/express/*` fire path

### Hygiene
- Centralized announce marker (`REACHY_ANNOUNCE_MARKER_FILE`)
- Ephemeral path registry (`docs/EPHEMERAL_PATHS.md`, `core/ephemeral_paths.py`)
- Debt inventory (`docs/DEBT.md`); D1/D2 flock+prune fixed; D3 usage logging
- Live page slim contracts; hermetic test imports

### Behaviour tweaks
- Antenna band debounce default 3
- `hey_luna` not in default armed set

## In progress
- Voice unification with conversation agent — `docs/VOICE_UNIFICATION.md` Phase 1
- Remote push when auth available

## Blocked
- `git push github master` — no interactive credentials / SSH key on this host
