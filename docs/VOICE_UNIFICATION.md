# Voice unification (started 2026-07-09)

## Problem
Reachy currently has **two speech stacks**:

1. **Conversation-agent realtime voice** (e.g. Hugging Face / OpenAI realtime session voice) — the “who you’re talking to” voice.
2. **Announcement TTS** (piper / supertonic / espeak / network) — notifications, greets, guard lines, motion `announce_text`.

Mismatch makes the robot sound like two characters. Announcement TTS is therefore **default OFF (WIP)** (`tts/gate.py`, Settings → Announcement TTS).

## Goals
1. One **persona-facing voice** for chat + high-visibility announces when possible.
2. Keep offline/on-device engines as **optional** fallbacks (disk + latency tradeoffs).
3. Clear operator UI: when stacks still differ, surface that honestly (chips, Voice tab).

## Current building blocks
| Piece | Role |
|-------|------|
| Personas | Session voice / attitude / greeting |
| Conversation backend | Realtime audio out |
| `tts/*` engines + gate | Announcement stack; optional extras |
| Animation audio | Separate **motion SFX**, not speech |
| Dual-audio chips | Show TTS gate + anim pick filter live |

## Phased plan
### Phase 0 — shipped
- Master TTS gate OFF by default
- Optional piper/supertonic install/uninstall
- WIP Voice banner + dual-audio chrome

### Phase 1 — alignment
- [x] Map persona.voice → announce voice for **piper** via `resolve_announce_voice` (live persona; file/env override still wins)
- [x] Soft-prefer **network TTS** when URL+key configured (does not rewrite engine file; hard-pinned `engine=piper` paths unchanged)
- [x] Document “chat voice vs announce voice” matrix on Voice tab + GET /voice/matrix (honest namespaces; no chat parity claim)
- [x] Keep gate OFF by default (no auto-enable on “match”)
- Residual: many notify/narrator paths still pin `announce_engine="piper"` — not flipped in Phase 1

Known `announce_engine="piper"` pins (intentional, hard-pinned; see #409):

| File | Paths |
|------|-------|
| `narrator/__main__.py` | news / dev / phil beats (narrator piper voices) |

### Phase 2 — runtime (production)
- [x] On persona switch, sync announce **voice file** to `Persona.voice` (piper id) via `set_current_persona` → `set_voice_selection` — **does not** touch gate or engine file
- [x] High-urgency / loud notifies: `announce_voice=None` on content desire → `resolve_announce_voice` maps current persona when gate ON; gate OFF suppresses speak (intro stays espeak)
- [x] **System capability policy** (boot spiel, help wake-word, guard enter/exit): always **default persona** voice via `tts.announce_policy.system_capability_announce_voice` — Reachy-as-system, not the active character. Greets remain **current persona**.

Policy table:

| Path | Voice source |
|------|----------------|
| Persona wake greet | `current_persona().voice` |
| Loud notify (no sender voice) | resolve → current persona / voice file |
| Boot / help / guard mode lines | `default_persona().voice` (system) |
| Master gate | default **OFF** (unchanged) |

### Phase 3 — WIP banner removal criteria
Remove Voice WIP banner only when **all** are true:
1. Active persona’s chat voice and announcement voice are the same provider family **or** gate stays OFF by default with clear copy.
2. Live chip can show a single “voice: &lt;persona&gt;” without lying about two stacks.
3. E2E: toggle gate ON, play announce, operator confirms match in a checklist.

## Non-goals (for now)
- Replacing conversation realtime with piper for the full dialogue
- Deleting espeak fallback
- Unifying **animation** `.ogg` SFX with speech (different layer)

## Related
- `docs/UI_UX_BEHAVIOUR_REPORT.md` § TTS / audio
- `docs/DEBT.md` D12
- Settings: Announcement TTS, Voice (WIP), Animation audio
