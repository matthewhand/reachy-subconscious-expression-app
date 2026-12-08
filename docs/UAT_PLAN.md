# 100% UAT Plan — Documented vs Working

**Last executed:** 2026-07-29 (honesty pass + UAT matrix recheck)  
**Code tip:** see `git log` / `STATUS.md`  
**Automated suite:** `tests/webui/test_uat_operator_matrix.py` (+ honesty suites under `tests/webui/test_glance_*`, `test_signals_*`)  
**Screenshot iterate:** `docs/UI_SCREENSHOT_ITERATE_LATEST.md`

This is the operator acceptance plan for production. **100% UAT** means:
every claimed operator capability is either (a) proven by automation, or
(b) listed as **LIVE-ROBOT ONLY** with an explicit step.

---

## 1. Verdict summary (automated pass)

| Layer | Status |
|-------|--------|
| Operator HTML pages load | Smoke coverage for 13 selected entry points in `OPERATOR_PAGES` |
| Control verbs POST | **PASS** |
| Guard APIs (pan/patrol/pitch/gallery/sessions) | **PASS** |
| Dual-audio config routes | **PASS** |
| Guardrails (x-data, cloak, Speak, live gallery) | **PASS** |
| Token preserved on redirects | **PASS** (after fix) |
| Live motors / mic / camera / speaker | **LIVE-ROBOT** (not hermetic) |

---

## 2. Doc claim vs reality matrix

| ID | Claim (docs) | Working? | Evidence | Live UAT |
|----|--------------|----------|----------|----------|
| C01 | WebUI :8082 | Deploy config | systemd + STATUS | Open URL |
| C02 | guardian + webui units | Yes | `systemd/*` | systemctl status |
| C06 | E-stop terminate motors | Yes (API+UI) | UAT + control tests | Press STOP under Guard |
| C08 | Mode pad Sleep/Active/Guard/Puppet | Yes | UAT markers | Cycle 1–4 |
| C09 | Guard stream + pan | Yes | UAT + guard unit | Engage Guard; pan |
| C10 | Puppet Fire/Preview/motors | Yes | UAT + express tests | Fire one emotion |
| C12 | Stream 403 when not engaged | Yes | `test_guard_stream` | Confirm no MJPEG idle |
| C16 | Notif bell + ack | Partial auto | UI+API | Trigger notify; ACK |
| C22 | TTS gate default OFF | Yes (product) | gate unit tests | Speak arms gate |
| C25 | Quiet mode | Yes | auto_quiet + Settings help | Q / quiet chip; critical drains; speech needs Announcement TTS |
| C27 | Persona switch | Yes on glance Active | personas select API | Change persona |
| C28 | Secondary active persona | **NOT available** | DEBT D5; honest UI | Expect directory only |
| C30 | ha_assist wake | **Stub** | DEBT D8–10 | Do not select |
| C32 | Voice WIP dual stack | Yes as WIP | voice page | Preview Speak |
| C40 | Animation SFX policy | Yes | animation_audio tests | Mute all vol 0% |
| — | Full gallery browse | Yes **Settings only** | UAT settings | Settings → Vision gallery |
| — | Panorama stitch | Yes Settings | panorama unit | Stitch panorama |
| — | Patrol hold / head pitch | Yes glance Guard | unit + UAT | Hold + pitch |
| — | Redirect keeps `?token=` | Yes after fix | UAT redirects | Bookmark `/?token=` |
| — | Glance offline lifecycle honesty | Yes after 2026-07-29 | `test_glance_lifecycle_honesty` | Offline/unknown must not claim NOW/Awake |
| — | Signals ambient suppressed / motor idle | Yes after 2026-07-29 | `test_signals_ambient_motor_honesty` | Conv-active mute chip; never `Motor: None` |
| — | Ambient chart window pills | Yes (≤5 h) | `test_ambient_chart_window_pills` | No 6 h pill (422) |

The optional MQTT event subscriber ships with the app. Configure its broker
and topic adapters to exercise live ingress. Read `/mqtt/subscriber/status`
for the current subscriber state.

### Explicit non-working / WIP (do not fail UAT for these)

| Item | Doc status |
|------|------------|
| Chat/announce voice parity | Phase 3 not claimed |
| External USER_GUIDE Overview/Guard/Motors Live tabs | **Stale IA** — Home is `/glance`; mode pad holds Guard/Puppet |
| Secondary active persona | Scope-reverted |
| Signals 2D HUD schematic | **Not on page** — Settings → Display toggle is dead/reserved (do not expect callouts) |
| Ambient threshold WebUI editor | **API only** — no Signals/Settings form |
| Per-toggle screenshot matrix for the guide | **Not built** — capture is one full-page PNG per route |

---

## 3. Automated UAT (run every release)

```bash
python -m pytest tests/webui/test_uat_operator_matrix.py -q
# Full release bucket also recommended:
python -m pytest tests/webui/ tests/unit/guard/ tests/unit/core/test_live_contracts.py -q
```

| Suite | Cases | What it proves |
|-------|-------|----------------|
| `test_uat_operator_matrix` | 32+ | Pages, verbs, guardrails, OpenAPI, token redirects |
| webui + guard unit | 300+ | Deep contracts |

---

## 4. Live-robot UAT checklist (operator, ~30–45 min)

### Preflight
- [ ] Record the running app revision or wheel digest, SDK version, and selected launch mode.
- [ ] Standalone mode only. Confirm the daemon, standalone Guardian and WebUI units are active. Confirm the daemon has no managed app running.
- [ ] Daemon-managed mode only. Compare daemon registration and current-app status with the shared motor lock. Confirm standalone Guardian is inactive. Use the [daemon procedure](DAEMON_APP_STATUS.md) for the ownership and shutdown checks.
- [ ] Open `http://<ip>:8082/glance` (or `?token=` if enforce off-box)
- [ ] Confirm **live** chip / no raw JS on page
- [ ] E-stop button visible (STOP on mobile)

### A. Safety
| # | Step | Pass criteria |
|---|------|---------------|
| A1 | Press **Terminate motors** / `E` | Motors stop; no sleep animation; message “E-stop requested…” |
| A2 | Under Guard, e-stop again | Patrol stops; stream may drop |
| A3 | Hang up mid-chat (`H` or Active button) | Chat ends; robot stays awake |
| A4 | SFX → **Mute all (vol 0%)** | Speakers silent for SFX **and** announce until SFX on |

### B. Modes
| # | Step | Pass criteria |
|---|------|---------------|
| B1 | Sleep | Motors rest; wake-word only |
| B2 | Active | Wake + conversation opens |
| B3 | Guard | ENGAGED; stream only when engaged |
| B4 | Puppet | Chat ends; tools pad; Fire works when not Sleep/Guard |
| B5 | Pending badges | Tab shows switching/now correctly |

### C. Guard
| # | Step | Pass criteria |
|---|------|---------------|
| C1 | Stream privacy | Standby: no live video |
| C2 | Pan L/C/R | Base turns on next patrol step |
| C3 | Patrol Hold | Sweep stops; pan still works |
| C4 | Head Up/Level/Down | Pitch changes next step |
| C5 | Settings gallery | Browse frames; Pin; Stitch panorama |

### D. Audio / Speak
| # | Step | Pass criteria |
|---|------|---------------|
| D1 | Announce off by default | N toggle works |
| D2 | Puppet Speak with announce off | Speaks; arms Announce |
| D3 | Voice page Speak | arms gate if off |
| D4 | Quiet 30m | Non-critical held; critical still drains (spoken only if Announcement TTS on) |

### E. Settings / auth
| # | Step | Pass criteria |
|---|------|---------------|
| E1 | `/?token=…` → glance | Token still in URL after redirect |
| E2 | Settings registry toggle | Save sticks; re-read live |
| E3 | Wake words arm ≥1 | Save armed set |
| E4 | Credentials admin | Set key (admin token) |

### F. Known WIP — document only
| # | Expectation |
|---|-------------|
| F1 | Voice banner WIP — chat voice ≠ announce voice OK |
| F2 | Personas settings is directory; switch on Active |
| F3 | Signals ambient chart may be incomplete — do not block ship |

---

## 5. API orphans (no full UI — acceptable)

| API | Operator path |
|-----|----------------|
| `GET /llm/health` | API / future chip |
| `GET /mqtt/status` | API only |
| `GET /primitives/recency` | API only |
| `/api/debug/*` | Dev only (public — ops risk) |
| `/personas/active*` | Stub 400 |

---

## 6. Gaps found this investigation → disposition

| Gap | Sev | Disposition |
|-----|-----|-------------|
| Redirects drop `?token=` | P0 | **Fixed** `webui/redirects.py` |
| Speak arm only HTML-level tests | P1 | **Fixed** UAT: `/voice/preview` arm=1 arms gate |
| Signals chart half-dead | P1 | **Fixed** mount ambient_chart + template x-for; HUD stays settings-only |
| night_volume vs mute-all | P1 | **Fixed** skip dim/restore when SFX mute-all latch active |
| Stale README IA | P2 | Prefer UI_UX report / this plan |
| Debug routes unauthenticated | P1 ops | Document; optional lock later |

---

## 7. Sign-off

| Role | Sign |
|------|------|
| Automated UAT | `pytest tests/webui/test_uat_operator_matrix.py` green |
| Live safety A1–A4 | Operator on robot |
| Live modes B1–B5 | Operator on robot |
| Release captain | Checklist + restart units |

**Ship rule:** Automated UAT must be green. Live A/B/C/D must be green on robot before calling production 100% complete. F items do not block if labeled WIP in UI.
