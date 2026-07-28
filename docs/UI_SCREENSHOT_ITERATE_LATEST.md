# UI screenshot iterate — report

**Status (post-follow-up):** honesty work items closed; skeptic P2 residuals fixed
(signals blurb, `_wsEverOk` + offline lifecycle gate, UAT_PLAN D4 TTS caveat,
topbar unknown chip styling, Alpine `@alpine:destroy` on Signals). Focused webui
honesty + UAT + x-data suites green at commit time.

> Not in scope of this run: exhaustive per-toggle Playwright capture matrix, or
> claim-by-claim alignment of every control against `USER_GUIDE.md`.

## Run config
- screenshot_dir: host screenshots dir (Playwright recapture)
- repo: reachy-subconscious-expression-app
- recapture_ok: true
- pages inventoried: 20
- lenses: 5
- max_fixes: 10
- implement: true

## Counts
| Stage | N |
|------|---|
| Raw findings | 588 |
| Verify queue | 32 |
| Confirmed | 26 |
| Work items | 10 |
| Implement results | 10 |
| Fixed/partial/already | 10 |

## Plan summary
Iteration focuses on operator honesty: one P1 glance lifecycle unification (unknown/offline must not claim Active NOW/Awake; overview and Active pad must share robotState), then Signals ambient/motor/chart/blurb honesty, Settings quiet-TTS and night-volume honesty, guard_express help parity, two mobile font-size fixes, and Settings Behaviour IA retitle. P3 density/touch polish and dead-HUD product choice are deferred.

## Confirmed findings
### glance-operator-safety-honesty-1 — P2 — Active shows NOW / Awake while topbar is OFFLINE
- page: glance lens: operator-safety-honesty
- issue: The Operating Mode pad asserts live robot presence (tab badge NOW, status strip Active · now, empty state and hint Awake) while the topbar truthfully shows offline and no live room audio. Operators can believe the robot is awake and ready for speech/chat when the live link is down and lifecycle is unconfirmed.
- evidence: Screenshot glance.png: simultaneous red OFFLINE + Room: … + Connecting… with Active tab NOW, strip 'Active · now · wake + open conversation…', empty 'Awake — not chatting. Speak when ready…'. Code: liveMode=(start!=='puppet')?start:'active' with start=initialMode||'active' (glance_mode.js ~251-258); badgeFor returns 'now' when liveMode===m && mode===m, title 'Robot is in this mode now' (~495-511); modeStatusStrip returns cap(view)+' · now' when view===robot (~1010-1019); activeHint returns 'Awake, not chatting — speak when ready…' when liveMode==='active' (~414-426); glance.html active-live-empty shows static Awake copy when liveMode==='active' (~282-287); base.html wsConnected false→topbar 'offline' (~19,405-410); glance.py resolve_live_mode() defaults to 'active' (~19-34). rg: no wsConnected/linkLive in glance_mode.js.
- code: reachy_subconscious_expression_app/webui/static/glance_mode.js (liveMode init, badgeFor, badgeTitle, modeStatusStrip, unifiedStatus, activeHint, activeStateLabel); reachy_subconscious_expression_app/webui/templates/glance.html (mode badges, mode-status-strip, active-live-empty, active-live-hint); reachy_subconscious_expression_app/webui/templates/base.html (topbar-ws-status / wsConnected); reachy_subconscious_expression_app/webui/routers/glance.py (resolve_live_mode → initial_mode default active)

### glance-operator-safety-honesty-2 — P2 — Guardian unknown is mapped to Active lifecycle
- page: glance lens: operator-safety-honesty
- issue: When guardian state is missing, /state returns state unknown (offline-safe). modeFromLive treats any non-empty state including unknown as active, and resolve_live_mode defaults to active. That turns an offline/unknown robot into a false Active lifecycle for tabs, NOW badge, and pad logic.
- evidence: Screenshot glance.png: OFFLINE + Active NOW + chip 'unknown' + 'Awake, not chatting'. server.py _state_guardian: missing file returns state 'unknown' (docstring: offline-safe for Signals). glance.py resolve_live_mode: only SLEEPING/guard special-cased, else return 'active' (probed: missing/empty/unknown/exception all -> active). glance_mode.js modeFromLive: if s==='sleeping' sleep else if s return active — so s='unknown' from applyLiveFromPayload(GET /state) sets liveMode='active'; activeStateLabel returns raw 'unknown'; activeHint/empty-state treat liveMode==='active' as Awake. Not fixed; not a WIP banner.
- code: reachy_subconscious_expression_app/webui/server.py (_state_guardian); reachy_subconscious_expression_app/webui/routers/glance.py (resolve_live_mode, /glance SSR initial_mode); reachy_subconscious_expression_app/webui/static/glance_mode.js (modeFromLive, applyLiveFromPayload, refreshFromState, activeStateLabel, activeHint); reachy_subconscious_expression_app/webui/templates/glance.html (NOW badge, active-live chip/empty-state)

### glance-operator-safety-honesty-3 — P1 — Split-brain status: Connecting vs unknown vs Awake vs OFFLINE
- page: glance lens: operator-safety-honesty
- issue: Three status surfaces disagree. Overview strip says Connecting… (robotState null), Active chip shows unknown with awake styling, pad copy says Awake, topbar says offline. Operators cannot trust a single truth for whether the robot can hear, chat, or move.
- evidence: Screenshot glance.png: topbar offline; overview … Connecting...; active-live-state unknown (green); hint and empty-state both Awake; Active tab NOW. Code: _overview_strip.html onWs sets robotState from sig.current_state only (hintLine → Connecting… when null); glance_mode.js applyLiveFromPayload uses sig.current_state || guardian.state; modeFromLive if (s) return 'active'; activeStateLabel returns raw unknown; activeHint Awake when liveMode==='active'; glance.html always chip--awake. Runtime check: missing guardian file → signals_snapshot current_state=None, server._state_guardian state=unknown.
- code: reachy_subconscious_expression_app/webui/templates/_overview_strip.html (onWs, hintLine); reachy_subconscious_expression_app/webui/static/glance_mode.js (applyLiveFromPayload, modeFromLive, activeStateLabel, activeHint); reachy_subconscious_expression_app/webui/templates/glance.html (active-live-state chip--awake); reachy_subconscious_expression_app/webui/state_source.py (signals_snapshot current_state); reachy_subconscious_expression_app/webui/server.py (_state_guardian unknown fallback); reachy_subconscious_expression_app/webui/templates/base.html (topbar-ws offline via wsConnected)

### glance-copy-ia-hierarchy-1 — P2 — Lifecycle labels disagree: idle vs awake vs unknown
- page: glance lens: copy-ia-hierarchy
- issue: Same lifecycle is labeled differently in stacked chrome layers, so operators cannot trust which word means “ready to chat.” Topbar prints raw current_state (idle). Active panel maps idle→awake but falls through raw tokens (unknown). Empty-state always claims Awake when liveMode is active. Screenshot showed topbar idle and panel unknown while copy still said Awake — not chatting.
- evidence: Screenshot /home/pollen/reachy-boot/screenshots/glance.png: Active card chip text 'unknown'; status line 'Awake, not chatting — speak when ready…'; empty-state 'Awake — not chatting…' (topbar here shows OFFLINE/Connecting rather than an idle chip, but the same-card unknown vs Awake conflict is visible). base.html live-state chip: x-text="wsState.signals.current_state.toLowerCase()" (raw token). glance_mode.js activeStateLabel: if (s === 'idle') return 'awake'; … return s; (unknown falls through). activeHint returns 'Awake, not chatting…' when liveMode==='active' || robotState==='idle'. glance.html active-live-empty: x-show="!chatLive() && (liveMode==='active' || robotState==='idle')" with hardcoded 'Awake — not chatting…'. modeFromLive maps any non-sleeping non-empty state (incl. unknown) to liveMode 'active'. server._state_guardian falls back to state 'unknown' when guardian snap missing. _overview_strip stateLabel returns raw robotState. Docs STATE_MACHINE.md: IDLE means awake/ready—UI renames inconsistently.
- code: reachy_subconscious_expression_app/webui/templates/base.html (live-state current_state.toLowerCase); reachy_subconscious_expression_app/webui/static/glance_mode.js (activeStateLabel, activeHint, modeFromLive); reachy_subconscious_expression_app/webui/templates/glance.html (active-live-state, active-live-empty); reachy_subconscious_expression_app/webui/templates/_overview_strip.html (stateLabel/hintLine); reachy_subconscious_expression_app/webui/server.py (_state_guardian unknown fallback)

### glance-copy-ia-hierarchy-2 — P3 — Four stacked “not chatting / Active means chat” messages
- page: glance lens: copy-ia-hierarchy
- issue: Information hierarchy collapses: mode status strip, panel blurb, active-live hint, and empty-state all restate the same idle-chat fact. Operators cannot scan a single primary line for “what’s true now” vs “how Active works.”
- evidence: Screenshot glance.png shows stacked: status 'Active · now · wake + open conversation · chat lives here only'; blurb 'Active = wake + conversation. Sleep / Guard / Puppet end chat.'; hint 'Awake, not chatting — speak when ready; Hang up is idle until a chat starts'; empty 'Awake — not chatting. Speak when ready, or change persona above.' Template: mode-shell__status always x-text=unifiedStatus(); panel-active mode-panel__blurb static; active-live-hint x-text=activeHint(); active-live-empty x-show=!chatLive()&&(liveMode==='active'||robotState==='idle') with static Awake text. JS activeHint idle branch returns 'Awake, not chatting — speak when ready; Hang up is idle until a chat starts'; unifiedStatus folds modeStatusStrip ('Active · now') + consequenceLine ('Active: wake + open conversation · chat lives here only').
- code: reachy_subconscious_expression_app/webui/templates/glance.html (mode-shell__status ~L85-88; panel-active blurb ~L251-254; active-live-hint ~L263-264; active-live-empty ~L282-287); reachy_subconscious_expression_app/webui/static/glance_mode.js (consequenceLine ~L348-356; unifiedStatus ~L370-392; activeHint ~L414-428; modeStatusStrip ~L1010-1020)

### glance-mobile-a11y-touch-1 — P3 — Sleep wake arm toggles stay ~32px tall on phones
- page: glance lens: mobile-a11y-touch
- issue: Per-word Not listening / Listening controls are forced to min-height 32px with higher specificity than the mobile 44px button rule, so Sleep wake pad remains below WCAG/Apple ~44px touch targets on phones.
- evidence: style.css L200-202: `.sleep-wake-arm .btn-group__btn { min-height: 32px; font-size: 11px; padding: 4px 8px; }` (specificity 0,2,0). style.css L1343/L1367 inside `@media (max-width: 600px)`: `.btn, button, .btn--small, .btn-group__btn { min-height: 44px; }` (`.btn-group__btn` = 0,1,0). No mobile re-override of `.sleep-wake-arm`. glance.html L166-185: buttons use classes `btn btn-group__btn sleep-wake-arm__idle|__live` with labels Not listening / Listening inside `.btn-group.sleep-wake-arm`. Grep shows only those four sleep-wake-arm rules; none raise height on small viewports. Screenshot glance.png shows Active/desktop Connecting UI, not Sleep wake pad.
- code: reachy_subconscious_expression_app/webui/static/style.css (.sleep-wake-arm .btn-group__btn L200-202; mobile .btn-group__btn L1367); reachy_subconscious_expression_app/webui/templates/glance.html (sleep-wake-arm Not listening/Listening L166-185)

### glance-mobile-a11y-touch-3 — P2 — 13px contenteditable fields trigger iOS focus zoom
- page: glance lens: mobile-a11y-touch
- issue: Puppet filter/TTS use contenteditable.catalog-search at font-size 13px. iOS Safari zooms focused fields under ~16px, shoving sticky topbar/mode chrome and making Speak/Fire harder mid-edit.
- evidence: Inspected style.css: `.catalog-search { ... font-size: 13px; min-height: 40px; ...}` (lines 274-278). No override under `@media (max-width: 600px)` (1343+). Inspected glance.html: TTS `div.puppet-tts-input.catalog-search contenteditable="plaintext-only" data-testid="puppet-tts-input"` next to Speak; filter `div.catalog-search contenteditable="plaintext-only" data-testid="express-catalog-filter"` above Fire. base.html viewport `width=device-width,initial-scale=1`. header sticky z-index 1000. live_page_contract STRUCTURAL_FORBIDDEN blocks bare input/textarea/select; comment allows contenteditable. test_webui.py asserts contenteditable for puppet TTS. Screenshot glance.png shows Active only — fields not visible; code path still live.
- code: reachy_subconscious_expression_app/webui/static/style.css (.catalog-search font-size:13px; mobile block ~1343); reachy_subconscious_expression_app/webui/templates/glance.html (puppet-tts-input + express-catalog-filter contenteditable); reachy_subconscious_expression_app/webui/templates/base.html (viewport); reachy_subconscious_expression_app/webui/live_page_contract.py (no bare input)

### glance-code-template-parity-1 — P2 — Overview strip and Active pad disagree on robot state
- page: glance lens: code-template-parity
- issue: On one /glance view the overview strip can say Connecting… while the Active pad asserts Active · now, a green unknown chip, and awake empty-state copy. Operators cannot tell which band is authoritative when guardian/WS is thin or offline.
- evidence: Screenshot glance.png: overview "… Connecting…", mode strip "Active · now · wake + open conversation…", chip "unknown", empty-state "Awake — not chatting…", topbar OFFLINE. _overview_strip.html onWs: robotState = (sig.current_state || '').toLowerCase() || null; hintLine returns 'Connecting…' when !robotState; loadOnce can set guardian.state but onWs has no guardian fallback and can clear it. glance_mode.js applyLiveFromPayload: robotState = (sig.current_state || st.guardian.state || '').toLowerCase() || null; modeFromLive treats any truthy non-sleeping state (including "unknown") as 'active' → modeStatusStrip "Active · now". server._state_guardian returns state "unknown" when live contract missing; signals_snapshot leaves current_state None in that case. ws.py always emits both signals and guardian.
- code: reachy_subconscious_expression_app/webui/templates/_overview_strip.html (onWs, loadOnce, hintLine); reachy_subconscious_expression_app/webui/static/glance_mode.js (applyLiveFromPayload, modeFromLive, modeStatusStrip, activeStateLabel, activeHint); reachy_subconscious_expression_app/webui/templates/glance.html (active-live-state / active-live-empty); reachy_subconscious_expression_app/webui/server.py (_state_guardian unknown fallback); reachy_subconscious_expression_app/webui/state_source.py (signals_snapshot current_state); reachy_subconscious_expression_app/webui/routers/ws.py

### glance-code-template-parity-2 — P2 — unknown lifecycle chip styled and empty-stated as Awake
- page: glance lens: code-template-parity
- issue: When robotState is the sentinel “unknown”, the Active card still applies chip--awake (healthy green) and the empty-state hardcodes “Awake — not chatting…”, so the UI claims the robot is awake while the chip text says unknown.
- evidence: Screenshot glance.png: green chip 'unknown' beside empty 'Awake — not chatting. Speak when ready…' and hint 'Awake, not chatting — speak when ready…' with header OFFLINE. glance.html:258-260 `:class="chatLive() ? 'chip--awake chip--state-listening' : 'chip--awake'"` always healthy when not chatLive. glance.html:282-286 empty x-show `!chatLive() && (liveMode==='active' || robotState==='idle')` with hardcoded 'Awake — not chatting…'. glance_mode.js activeStateLabel: idle→awake, unmapped states `return s` (so 'unknown'). activeHint: `if (this.liveMode === 'active' || this.robotState === 'idle') return 'Awake, not chatting…'`. modeFromLive: `if (s) return 'active'` so unknown→active. server.py _state_guardian documents intentional state 'unknown' when guardian file missing.
- code: reachy_subconscious_expression_app/webui/templates/glance.html (active-live-state chip class; active-live-empty); reachy_subconscious_expression_app/webui/static/glance_mode.js (chatLive, activeStateLabel, activeHint, modeFromLive, applyLiveFromPayload); reachy_subconscious_expression_app/webui/server.py (_state_guardian unknown sentinel); reachy_subconscious_expression_app/webui/state_source.py (signals.current_state from guardian)

### glance-code-template-parity-3 — P2 — NOW badge and Active · now for unknown/non-lifecycle states
- page: glance lens: code-template-parity
- issue: modeFromLive maps any truthy non-sleeping state string (including “unknown”) to liveMode active, so badgeFor paints NOW and modeStatusStrip says Active · now even when lifecycle is not a real Active/idle session.
- evidence: Screenshot glance.png: OFFLINE + Active tab badge 'NOW' + strip 'Active · now · wake + open conversation…' + chip 'unknown' + hint 'Awake, not chatting…'. glance_mode.js modeFromLive: if (s === 'sleeping') sleep; if (s) return 'active' — so s==='unknown' → active. badgeFor: liveMode===m && mode===m → 'now'. modeStatusStrip: view===robot → cap(view)+' · now'. activeHint: liveMode==='active' → Awake copy while activeStateLabel returns raw 'unknown'. glance.py resolve_live_mode returns 'active' unless SLEEPING/guard. server._state_guardian docs say missing guardian → state 'unknown' rather than guessing — contradictory to glance mapping. operatingMode sets liveMode from initial_mode default 'active', so NOW appears even pre-WS.
- code: reachy_subconscious_expression_app/webui/static/glance_mode.js (modeFromLive, badgeFor, modeStatusStrip, activeHint, activeStateLabel, operatingMode liveMode init); reachy_subconscious_expression_app/webui/routers/glance.py (resolve_live_mode); reachy_subconscious_expression_app/webui/templates/glance.html (badge + status strip + active-live chip); reachy_subconscious_expression_app/webui/server.py (_state_guardian unknown fallback)

### settings-operator-safety-honesty-1 — P2 — Quiet mode claims critical always speaks while Announcement TTS is off
- page: settings lens: operator-safety-honesty
- issue: On the same Audio & voice panel, Quiet mode help promises that critical urgency (alarms/leaks/fire) ALWAYS bypasses quiet mode, while Announcement TTS (WIP) is unchecked. The TTS master gate silences all subconscious announce paths (including critical notification desires), so the safety assurance is false when the gate is off.
- evidence: Screenshot settings.png: Announcement TTS (WIP) unchecked; Quiet mode ON; help ends with critical ALWAYS bypasses. settings.html:263-265: "Critical urgency (alarms/leaks/fire) ALWAYS bypasses quiet mode." settings_registry tts_enabled help: master switch OFF by default for notifications/guard/boot. tts/gate.py: DEFAULT_ENABLED=False; missing file returns off. motion_executor.py: announce_text = desire.announce_text if _tts_master_on() else None; log "announce suppressed (tts master gate OFF/WIP)"; tts_only path same. engines.speak(): if not tts_enabled(): log "speak suppressed" return False. quiet.py/drainer.py: critical still drains during quiet—so quiet bypass works, but speech still depends on TTS gate.
- code: reachy_subconscious_expression_app/webui/templates/settings.html (Quiet mode help); reachy_subconscious_expression_app/webui/settings_registry.py (tts_enabled); reachy_subconscious_expression_app/tts/gate.py; reachy_subconscious_expression_app/subconscious/motion_executor.py (_tts_master_on, announce strip); reachy_subconscious_expression_app/tts/engines.py (speak gate); reachy_subconscious_expression_app/notifications/quiet.py; reachy_subconscious_expression_app/notifications/drainer.py (critical-only quiet drain); reachy_subconscious_expression_app/webui/routers/notifications.py (Quiet API docstring); /home/pollen/reachy-boot/screenshots/settings.png

### settings-operator-safety-honesty-2 — P2 — Night badge says 'NIGHT — dimmed' from clock phase, not applied volume
- page: settings lens: operator-safety-honesty
- issue: The night-volume phase badge labels phase==='night' as 'NIGHT — dimmed', implying PCM was reduced. API status exposes applied_phase separately; the UI never uses it. With top bar offline, operators can still see a definitive dimmed claim even if the scheduler never applied the dim.
- evidence: Screenshot /home/pollen/reachy-boot/screenshots/settings.png: top bar OFFLINE; Night-time volume badge shows 'NIGHT — dimmed' with night volume 1% and window 20:15–07:00. settings.html L306-309 sets this.phase = b.phase only; L351-353 x-text is phase === 'night' ? 'NIGHT — dimmed' : ...; applied_phase does not appear anywhere in settings.html. night_volume.py status() returns phase from wall-clock is_night() and applied_phase from persisted state; tick() on set_percent failure returns 'dim-failed' and does not record applied_phase; scheduler is started in subconscious/service.py (body), not webui. GET /night_volume just returns night_volume.status().
- code: reachy_subconscious_expression_app/webui/templates/settings.html (night-volume-phase x-text/load); reachy_subconscious_expression_app/audio/night_volume.py (status phase vs applied_phase; tick dim-failed); reachy_subconscious_expression_app/webui/routers/behaviours.py (GET/POST /night_volume); reachy_subconscious_expression_app/subconscious/service.py (spawn_default_scheduler)

### settings-copy-ia-hierarchy-1 — P2 — “Behaviour” labels four different IA nodes
- page: settings lens: copy-ia-hierarchy
- issue: Operators see Behaviour as a settings sub-nav group, as the active link “Core & behaviour”, as the page H2 “Settings — Behaviour”, and as one accordion section among five (Audio & voice, Vision & guard, Behaviour, Integrations, Display). The /settings page is a multi-domain core-config hub, not “Behaviour only”, so the title and nav claim a narrower scope than the body delivers.
- evidence: Screenshot /home/pollen/reachy-boot/screenshots/settings.png: sub-nav shows group BEHAVIOUR + active “Core & behaviour”; H2 “Settings — Behaviour”; open “Audio & voice” plus collapsed “Vision & guard”, “Behaviour 9 settings”, “Integrations”, “Display”. Code: server.py SETTINGS_NAV = ("Behaviour", [("settings", "Core & behaviour"), ("signals", "Signals")]); settings.html line 60 `<h2>Settings — Behaviour</h2>` and `{% call section("behaviour", "Behaviour", panels=1) %}` alongside audio/vision/integrations/display macros; settings_registry.py SECTIONS = Audio & voice, Vision & guard, Behaviour, Integrations, Display with DEFAULT_SECTION="behaviour"; routers/settings.py module docstring still says “Settings — Behaviour section”; tests (test_settings_page.py / test_settings_registry.py) pin five sections and multi-domain bucketing under /settings. Screenshot matches current templates (not stale).
- code: reachy_subconscious_expression_app/webui/server.py (SETTINGS_NAV); reachy_subconscious_expression_app/webui/templates/settings.html (h2 + section macros); reachy_subconscious_expression_app/webui/templates/base.html (settings-subnav group labels); reachy_subconscious_expression_app/webui/settings_registry.py (SECTIONS); reachy_subconscious_expression_app/webui/routers/settings.py (module docstring)

### settings-copy-ia-hierarchy-3 — P3 — “Integrations” appears as accordion, settings page, and nav group
- page: settings lens: copy-ia-hierarchy
- issue: Three different homes share the word Integrations: (1) collapsed accordion “Integrations · 1 setting” on /settings (MCP tools in conversation), (2) SETTINGS_NAV item “Integrations” → /integrations, (3) nav group “Extend & integrations” also holding MCP Bridges. Operators cannot tell which place configures bridges vs conversation tool exposure vs third-party services.
- evidence: Screenshot settings.png: sub-nav shows EXTEND & INTEGRATIONS with items Tools/Skills/Agents/MCP Bridges/Integrations and page body shows collapsed accordion “Integrations 1 setting”. server.py SETTINGS_NAV: ("Extend & integrations", [..., ("mcp_bridges", "MCP Bridges"), ("integrations", "Integrations")]). settings_registry.py SECTIONS: Section("integrations", "Integrations", 3); Setting mcp_in_conversation section="integrations", help includes “Only bridges you've enabled on the Integrations tab”. settings.html: {% call section("integrations", "Integrations") %} with comment that it is the MCP-in-conversation card. integrations.html h2 Integrations describes outbound categorisation→external services; mcp_bridges.html h2 MCP Bridges is the bridge toggle/test surface. tests/webui/test_settings_registry.py asserts by_section["integrations"] == {"mcp_in_conversation"}.
- code: reachy_subconscious_expression_app/webui/server.py (SETTINGS_NAV); reachy_subconscious_expression_app/webui/settings_registry.py (SECTIONS integrations + mcp_in_conversation help/section); reachy_subconscious_expression_app/webui/templates/settings.html (section integrations accordion); reachy_subconscious_expression_app/webui/templates/base.html (settings-subnav group_label + settings-link-integrations); reachy_subconscious_expression_app/webui/templates/integrations.html; reachy_subconscious_expression_app/webui/templates/mcp_bridges.html

### settings-mobile-a11y-touch-1 — P3 — Registry checkboxes and power radios are far below 44px touch targets
- page: settings lens: mobile-a11y-touch
- issue: Behaviour toggles (antennas, mood micro-expressions, announcement TTS, normalize, night-volume, power Auto/AC/battery) use bare native checkbox/radio controls. Labels only use gap:6px and font-size 12–13px with no min-height/min-width padding. Fat-finger misses are likely on phones, and auto-save checkboxes raise accidental-toggle risk.
- evidence: settings.html L164–171: bool labels style="display:inline-flex;align-items:center;gap:6px;font-size:13px" wrapping bare <input type="checkbox"> with @change="s.auto_save && save(s)". L588–601: power radios same inline-flex/gap:6px/font-size:13px pattern. L358–360: night-volume checkbox same. style.css L1343–1369 @media (max-width:600px): .btn, button, .btn--small, .btn-group__btn { min-height: 44px } and nav.subnav a min-height:44px; no rules for input[type=checkbox|radio] or setting labels (grep of style.css finds zero checkbox/radio sizing). Screenshot settings.png: small unchecked/checked native squares on Audio rows (Antennas follow noise, Mood-aware micro-expressions, Announcement TTS, Normalize TTS loudness, Night-time volume).
- code: reachy_subconscious_expression_app/webui/templates/settings.html (bool labels ~164–171; night-volume ~358–360; power radios ~588–601); reachy_subconscious_expression_app/webui/static/style.css (@media max-width:600px ~1343–1380); reachy_subconscious_expression_app/webui/settings_registry.py (auto_save=True on many bool settings e.g. antenna, micro_expr_mood, tts_enabled)

### settings-mobile-a11y-touch-2 — P2 — Number/time/select fields are tiny and use <16px text (hard to tap + iOS zoom)
- page: settings lens: mobile-a11y-touch
- issue: Quiet minutes, peak target, night volume %, time pickers, and choice <select>s use padding:3px 6px, widths 70–80px, and label/select font-size 12px. On iOS Safari, focused inputs under 16px zoom the page and make sticky chrome harder to dismiss. Editing 0.95 / 30 / HH:MM is error-prone on touch.
- evidence: Screenshot settings.png: peak target '0.95' short dark box + Save; Quiet 'minutes 30'; Night 'from 20:15' 'to 07:00' 'night volume % 1'. Code: settings.html L174–181 number label font-size:12px + input style="width:80px;...padding:3px 6px"; L186–189 select padding:3px 6px;font-size:12px; L276–279 quiet minutes width:70px;padding:3px 6px under font-size:12px; L362–381 night time/number same padding/widths. style.css @media (max-width:600px) L1343–1410 sets .btn min-height:44px but has no rule enlarging settings inputs/selects; body base font is 15px (L33–37) so inherited 12px on these controls is intentional via inline/label styles.
- code: reachy_subconscious_expression_app/webui/templates/settings.html (~173–193, ~276–281, ~362–381); reachy_subconscious_expression_app/webui/static/style.css (@media max-width:600px ~1343–1410; .form-field input/select font-size:12px ~1299–1309)

### settings-code-template-parity-2 — P3 — 2D HUD Display toggle is dead UI (default on, not on Signals)
- page: settings lens: code-template-parity
- issue: Settings → Display still renders a live-looking auto-save checkbox for 2D HUD while product code and help admit Signals no longer shows the HUD. Operators can flip a default-on control with no observable effect.
- evidence: Inspected screenshot: Display accordion shows '2 settings'. settings_registry.py key=hud_2d label='2D HUD' auto_save=True section=display help quotes: 'The slim Signals monitoring page does not show this HUD — the toggle is not wired to live Signals. Default on'. signals.html has ambient/auto-quiet/motor/ambient-chart only; no _hud2d_svg include, no hud_2d.js, no {% if hud_2d %}. Grep of webui: only consumers of hud.enabled/set_enabled are settings_registry _hud_2d_get/_put; routers/config_tabs has zero hud matches; server._render injects topbar_thumb for base.html but not hud_2d. test_hud_2d.py asserts 'hud-box-' not in live signals HTML regardless of toggle; test_settings_registry asserts display == {hud_2d, topbar_thumb}.
- code: /home/pollen/reachy-subconscious-expression-app/reachy_subconscious_expression_app/webui/settings_registry.py; /home/pollen/reachy-subconscious-expression-app/reachy_subconscious_expression_app/webui/templates/signals.html; /home/pollen/reachy-subconscious-expression-app/reachy_subconscious_expression_app/webui/hud.py; /home/pollen/reachy-subconscious-expression-app/reachy_subconscious_expression_app/webui/templates/settings.html; /home/pollen/reachy-subconscious-expression-app/reachy_subconscious_expression_app/webui/server.py; /home/pollen/reachy-subconscious-expression-app/tests/webui/test_hud_2d.py; /home/pollen/reachy-subconscious-expression-app/tests/webui/test_settings_registry.py

### settings-code-template-parity-3 — P2 — guard_express help claims Guard-tab emotion picker that has no UI
- page: settings lens: code-template-parity
- issue: Express-on-detection help tells operators to pick eligible emotions and random/sequential order on the Guard tab, but no template renders that picker; the Settings card only exposes the enabled bool. API still returns emotions/order/choices, so backend and help outrun the WebUI.
- evidence: Inspected settings_registry.py Setting guard_express help: "Pick which emotions are eligible and whether they're chosen at random or in sequence on the Guard tab." fields=[Field("enabled", "bool", "Express on person detection") only]. _guard_express_get returns enabled/emotions/order/choices; _guard_express_put docstring: "bespoke guard UI (toggle / checkbox list / order radio)". settings.html card loop is template x-for="f in s.fields" (bool/number/choice only). Grep of webui/templates and webui/static: zero express_emotions/express_order/guard_express UI bindings outside settings_registry.py. live_page_contract.py: "Guard tab retired — operator surface lives under Operating Mode Guard."; config_tabs.py /guard redirects to /glance?mode=guard. glance.html has manual express catalog, not guard alert emotion eligibility/order. Screenshot settings.png shows Settings Behaviour with collapsed "Vision & guard 10 settings" (guard_express lives there as enabled-only card when expanded).
- code: /home/pollen/reachy-subconscious-expression-app/reachy_subconscious_expression_app/webui/settings_registry.py; /home/pollen/reachy-subconscious-expression-app/reachy_subconscious_expression_app/webui/templates/settings.html; /home/pollen/reachy-subconscious-expression-app/reachy_subconscious_expression_app/webui/live_page_contract.py; /home/pollen/reachy-subconscious-expression-app/reachy_subconscious_expression_app/webui/routers/config_tabs.py; /home/pollen/reachy-subconscious-expression-app/reachy_subconscious_expression_app/guard/settings.py

### signals-operator-safety-honesty-1 — P2 — Ambient chip never surfaces mic-suppressed; null RMS shows as 0.000
- page: signals lens: operator-safety-honesty
- issue: When the conversation app owns the mic, ambient state sets suppressed=true and rms_now=null. The documented operator contract is to show muted/conv-active instead of live room levels. The Signals live chip only renders classification + (rms_now||0), so a suppressed snapshot looks like real quiet silence at 0.000 and never labels suppression. Operator can mis-read auto-quiet/room state during chat.
- evidence: signals.html L16-17: x-text="amb ? (amb.classification + ' · RMS ' + (amb.rms_now||0).toFixed(3)) : ''" — no amb.suppressed. server.py _StateAmbientNoise: "suppressed: true while the conv-app owns the mic — the Signals tab renders \"muted: conv active\" instead of stale numbers." tests/webui/test_state_endpoint.py test_state_ambient_noise_suppressed_surfaces_correctly docstring: "Signals tab renders \"muted: conv active\"; /state must propagate the flag" — only asserts JSON suppressed=true. ambient_noise.py: rms_now=None when suppressed; classify(None)->silent. ambient_chart.js L185-192: null rms breaks line (chart OK). JS-equivalent: suppressed {silent,rms_now:null} chip text = 'silent · RMS 0.000'. Grep templates/: no muted/suppressed handling on Signals chip.
- code: reachy_subconscious_expression_app/webui/templates/signals.html; reachy_subconscious_expression_app/webui/server.py (_StateAmbientNoise); reachy_subconscious_expression_app/audio/ambient_noise.py (snapshot suppressed/rms_now=null); reachy_subconscious_expression_app/webui/static/ambient_chart.js (handles null); tests/webui/test_state_endpoint.py

### signals-operator-safety-honesty-2 — P2 — Motor line shows Python None and never live-refreshes
- page: signals lens: operator-safety-honesty
- issue: Motor primitive is SSR-only from snap.motor_controller. When the contract file exists with current_primitive=null, Jinja .get returns None and renders the string None (default idle only applies if the key is missing). Alpine load() polls ambient/history but never motor_controller, so the monitoring page freezes an unusable/false motor label while ambient updates every 3s.
- evidence: Screenshot shows 'Motor: None'. Template L39: {{ (snap.motor_controller or {}).get('current_primitive', 'idle') if snap else 'n/a' }} with no Alpine bind. signals() load only sets amb and hist from GET /state. Live motor file: current_primitive null, motors_at_rest false. Jinja repro with current_primitive=None renders 'None'. motor_state.py schema + _empty_state use None for idle. signals_snapshot passes motor_controller through unchanged.
- code: reachy_subconscious_expression_app/webui/templates/signals.html; reachy_subconscious_expression_app/subconscious/motor_state.py; reachy_subconscious_expression_app/webui/state_source.py (signals_snapshot motor_controller); reachy_subconscious_expression_app/webui/routers/config_tabs.py (signals() snap=signals_snapshot())

### signals-operator-safety-honesty-3 — P2 — Chart pill labeled 6 h requests an invalid window and breaks the chart
- page: signals lens: operator-safety-honesty
- issue: WINDOW_PILLS includes {label:'6 h', s:21600} while GET /ambient_noise/history enforces since_s le 18000 (5 h). Clicking 6 h produces HTTP 422, chartSlot shows fetch failed — an active-looking control that is not a valid operator choice. Duplicate intent of 5 h max makes the label itself dishonest.
- evidence: Screenshot /home/pollen/reachy-boot/screenshots/signals.png shows pills 5 min, 30 min, 1 h (active), 6 h, 5 h max above the ambient chart. ambient_chart.js WINDOW_PILLS includes { label: '6 h', s: 21600 } with comment capped server-side at 18000 == 5h and { label: '5 h max', s: 18000 }; fetch uses /ambient_noise/history?since_s=${sinceS}, throws on !r.ok, and chartSlot shows chart fetch failed. state.py sets _AMBIENT_HISTORY_MAX_SINCE_S = 18000 and since_s Query(..., ge=1, le=_AMBIENT_HISTORY_MAX_SINCE_S). test_history_endpoint_caps_since_s_at_five_hours asserts since_s > 18000 yields 422. Local repro: since_s=21600 -> 422 Input should be less than or equal to 18000; since_s=18000 -> 200.
- code: reachy_subconscious_expression_app/webui/static/ambient_chart.js; reachy_subconscious_expression_app/webui/routers/state.py; tests/webui/test_ambient_history_endpoint.py

### signals-visual-layout-density-1 — P3 — Ambient chart Y-scale leaves most of the plot empty
- page: signals lens: visual-layout-density
- issue: The core monitoring surface spends most of its fixed 180px height on empty very_loud/loud threshold fill while the live RMS line sits in a thin strip along the bottom. Operators cannot read normal quiet-room dynamics at a glance when a single spike expands yMax.
- evidence: Screenshot signals.png (2026-07-29): Y top 0.75, vast dark-red upper band, cyan trace hugging bottom with one mid spike; chip quiet·RMS 0.006. ambient_chart.js L57 DEFAULT_HEIGHT=180; L105-110 yMax=Math.max(0.5,maxRms*1.5); L125-132 bands very_loud=[th.loud,yMax]. signals.html L30-35 #ambient-chart mount. Math: silent+quiet ≈3.4% of yMax=0.75; very_loud 78.7%. Git: y-scale formula unchanged since M50.5; only fallback thresholds updated in c0a0e09.
- code: reachy_subconscious_expression_app/webui/static/ambient_chart.js (DEFAULT_HEIGHT, yMax, bands very_loud); reachy_subconscious_expression_app/webui/templates/signals.html (#ambient-chart); reachy_subconscious_expression_app/audio/ambient_noise.py (DEFAULT_THRESHOLDS loud=0.16)

### signals-copy-ia-hierarchy-1 — P2 — Blurb misroutes thresholds and 2D HUD to Core & behaviour
- page: signals lens: copy-ia-hierarchy
- issue: The page intro tells operators that ambient thresholds and the 2D HUD live under Settings → Core & behaviour. Ambient class thresholds have no editor on Core & behaviour (API-only after slim-down). 2D HUD is a Display-section registry setting, not Behaviour. Operators already on the Behaviour/Signals subnav follow a wrong IA path and never find either control.
- evidence: Screenshot signals.png blurb: “Thresholds and 2D HUD toggle live under Settings → Core & behaviour…”. signals.html L5–10 (data-testid=signals-blurb) same text + link to /settings. server.py SETTINGS_NAV labels slug settings as “Core & behaviour”. settings_registry.py SECTIONS: Behaviour vs Display separate; hud_2d Setting has section="display" and help notes slim Signals does not show the HUD. settings.html Behaviour section = power panel only; Display section is empty host for registry cards (comment: 2D HUD + top-bar). No ambient-threshold form in any webui template; only state.py GET/POST /ambient_noise/thresholds. Antenna Setting help: “Tune the class thresholds on the Signals tab.” (settings_registry.py ~639) — contradicts Signals blurb and actual UI.
- code: reachy_subconscious_expression_app/webui/templates/signals.html; reachy_subconscious_expression_app/webui/settings_registry.py (SECTIONS, antenna help, hud_2d section=display); reachy_subconscious_expression_app/webui/templates/settings.html (behaviour vs display sections); reachy_subconscious_expression_app/webui/server.py (SETTINGS_NAV); reachy_subconscious_expression_app/webui/routers/state.py (/ambient_noise/thresholds)

### signals-copy-ia-hierarchy-2 — P3 — Motor status prints Python None instead of operator language
- page: signals lens: copy-ia-hierarchy
- issue: When the motor controller file exists but no primitive is playing, current_primitive is JSON null. Jinja .get(..., 'idle') only defaults on missing keys, so the UI shows the literal string None. That reads like a bug, not idle/rest, and the bare label Motor: does not match the blurb’s motor primitive framing.
- evidence: Screenshot bottom line: 'Motor: None'. Template signals.html L39: {{ (snap.motor_controller or {}).get('current_primitive', 'idle') if snap else 'n/a' }}. motor_state.py schema and writers set current_primitive to None when idle. Personally ran Jinja2: snap with current_primitive=None renders 'None'; missing key renders 'idle'; playing name renders correctly. Code still unfixed; tests only check for 'Motor' substring.
- code: reachy_subconscious_expression_app/webui/templates/signals.html; reachy_subconscious_expression_app/subconscious/motor_state.py; reachy_subconscious_expression_app/webui/state_source.py (signals_snapshot motor_controller)

### signals-mobile-a11y-touch-1 — P3 — Chart window pills undersized and missing toggle a11y
- page: signals lens: mobile-a11y-touch
- issue: Ambient history window controls are painted as compact chips (2px×8px padding, 11px type) with no min-width, no aria-pressed/aria-current, and no group label. On the screenshot the five pills read as ~20–24px tall; short labels like “1 h” / “6 h” stay narrow. Global mobile CSS only forces button min-height at ≤600px and does not guarantee ≥44×44 width or spacing—easy mis-taps and opaque AT state for a primary control on this page.
- evidence: Screenshot signals.png (1280×900): five pills “5 min…5 h max”, active “1 h” green. Measured green fill bbox ≈36px tall ×33px wide. ambient_chart.js renderPills: wrap gap 4px; b.style.cssText includes `padding:2px 8px;font-size:11px;border-radius:10px...` and only border/background color for active—no aria-pressed, no aria-label on wrap. style.css: `button{min-height:36px}` (L730–735); `@media (max-width:600px){ .btn, button, .btn--small, .btn-group__btn { min-height: 44px; } }` (L1367) with min-width only on specific controls (notif-btn/topbar-thumb), not these pills.
- code: /home/pollen/reachy-subconscious-expression-app/reachy_subconscious_expression_app/webui/static/ambient_chart.js; /home/pollen/reachy-subconscious-expression-app/reachy_subconscious_expression_app/webui/static/style.css

### signals-mobile-a11y-touch-2 — P3 — Window pill bar full rebuild drops focus after each pick
- page: signals lens: mobile-a11y-touch
- issue: Selecting a time window clears pillsSlot.innerHTML and rebuilds every button. Keyboard and switch users lose focus mid-control; assistive tech may re-announce the whole toolbar. Touch users also get an unnecessary flash/jank on every change.
- evidence: Inspected ambient_chart.js: function renderPillsBar() { pillsSlot.innerHTML = ''; pillsSlot.appendChild(renderPills(sinceS, (s) => { sinceS = s; renderPillsBar(); fetchAndRender(); })); }. renderPills() creates fresh button elements with only click handlers and inline active styling—no .focus(), no aria-pressed/aria-current. Comment above mount notes pillsSlot exists to avoid pill flicker on refresh ticks, but onPick still rebuilds the whole bar. Screenshot signals.png shows the five pills with 1 h active (green) only—static active style, no focus ring path. tests/webui only assert the module is servable (export function mount), not focus retention after pick.
- code: /home/pollen/reachy-subconscious-expression-app/reachy_subconscious_expression_app/webui/static/ambient_chart.js (renderPills, renderPillsBar ~L220-292); /home/pollen/reachy-subconscious-expression-app/reachy_subconscious_expression_app/webui/templates/signals.html (#ambient-chart mount); /home/pollen/reachy-boot/screenshots/signals.png

## Work items
- **glance-operator-safety-honesty-3** (P1) Unify glance lifecycle: no NOW/Awake for unknown/offline; one robotState truth
  - test: tests/webui/test_glance_lifecycle_honesty.py: (1) monkeypatch missing guardian + state 'unknown'; GET /state asserts signals.current_state and guardian.state agree on a non-null lifecycle token (prefer 'unknown'). (2) resolve_live_mode() is not a confirmed 'active' lifecycle for missing/unknown (panel default may still open Active only if code separates panel vs liveMode). (3) Source contracts on glance_mode.js: modeFromLive does not map ''/'unknown' to 'active'; badgeFor/modeStatusStrip only emit 'now' for confirmed lifecycle states and not when link/state unconfirmed; activeHint has an explicit unknown/offline branch before Awake. (4) _overview_strip.html onWs uses same expression as applyLiveFromPayload (sig.current_state || guardian.state). (5) glance.html active-live-state class is not unconditional chip--awake; active-live-empty does not hardcode sole Awake copy without live-confirmed gate.
  - fix: (a) state_source.signals_snapshot: emit current_state='unknown' (not null) when guardian missing/empty — match _state_guardian. (b) overviewStrip.onWs: robotState = (sig.current_state || guardian.state || '').toLowerCase() || null. (c) modeFromLive: only real active-lifecycle tokens (idle/listening/thinking/speaking/muted/conversing) → 'active'; sleeping → sleep; guard → guard; unknown/empty → null (do not set liveMode). (d) resolve_live_mode: do not default missing/unknown to confirmed active; keep SSR panel default separate from liveMode seed if needed. (e) badgeFor/modeStatusStrip/activeHint/activeStateLabel: no bare 'now'/'Awake' when !wsConnected or robotState in {null,'','unknown'}; empty-state bind dynamic offline/unknown copy; chip class neutral/warn for unknown not chip--awake. (f) Optionally gate presence on body.wsConnected / recent good applyLiveFromPayload.
- **signals-operator-safety-honesty-1** (P2) Signals ambient chip surfaces mic-suppressed; Motor never prints None
  - test: tests/webui/test_signals_ambient_motor_honesty.py: (1) GET /signals (or template source) assert ambient chip x-text branches on amb.suppressed and includes muted/conv-active wording; assert not sole (amb.rms_now||0) without suppressed guard. (2) monkeypatch REACHY_MOTOR_STATE_FILE with current_primitive=null; GET signals page assert 'Motor: None' not in HTML and idle (or operator idle label) appears in [data-testid=signals-motor]; with a playing name, name still renders. (3) Optional: assert motor span has Alpine x-text or load() reads subconscious/motor_controller so it can refresh.
  - fix: In signals.html chip: if amb.suppressed show 'muted: conv active' (or equivalent); else classification + null-safe RMS (never coerce null→0.000). Motor: ((snap.motor_controller or {}).get('current_primitive')) or 'idle' (snap missing → n/a). Prefer Alpine motorPrim from /state poll (subconscious or signals.motor_controller) with x-text so the line tracks the 3s refresh.
- **signals-operator-safety-honesty-3** (P2) Remove invalid 6 h ambient history pill (422)
  - test: tests/webui/test_ambient_chart_window_pills.py (or extend test_ambient_history_endpoint.py): GET /static/ambient_chart.js; assert every WINDOW_PILLS s value is <= 18000 and no pill with s=21600 / label '6 h'; assert GET /ambient_noise/history?since_s=21600 still 422.
  - fix: Remove {label:'6 h', s:21600} from WINDOW_PILLS; keep 5 h max at 18000; fix misleading 'capped server-side' comment (server rejects, does not clamp). Optional client clamp of sinceS to 18000 before fetch.
- **signals-copy-ia-hierarchy-1** (P2) Signals blurb: honest homes for thresholds and 2D HUD
  - test: tests/webui/test_signals_blurb_ia.py: GET /signals; assert data-testid=signals-blurb does not claim thresholds live under Core & behaviour; if 2D HUD mentioned, points to Display/Settings Display not Behaviour; optionally assert antenna Setting help does not say 'Signals tab' for thresholds unless an editor exists; GET /settings still has settings-section-display.
  - fix: Rewrite signals.html blurb: ambient class thresholds = API-only (or link if editor returns); 2D HUD = Settings → Display. Align antenna Setting help in settings_registry.py with the same truth.
- **settings-operator-safety-honesty-1** (P2) Quiet mode help must not promise spoken critical when TTS gate is off
  - test: tests/webui/test_settings_page.py (or test_settings_quiet_tts_honesty.py): GET /settings; Quiet help still mentions critical drains/bypasses quiet batching but must not claim unconditional spoken delivery; must mention Announcement TTS / spoken only when TTS on (or equivalent). Optional unit: gate off → speak suppressed / announce stripped for critical path.
  - fix: Rewrite Quiet mode help in settings.html (and notifications.py docstring if it asserts absolute speak): critical still drains during quiet; spoken output requires Announcement TTS. Optional live caveat when tts_enabled is false.
- **settings-operator-safety-honesty-2** (P2) Night badge: dimmed only when applied_phase is night
  - test: tests/webui/test_settings_page.py: assert night-volume panel JS/HTML references applied_phase; badge string is not solely phase==='night'→'NIGHT — dimmed'. With isolated night state applied_phase=None and phase night, GET /night_volume returns that shape; after fix template binds dimmed wording to applied_phase==='night' (e.g. pending/not applied otherwise).
  - fix: Load/store applied_phase from GET /night_volume; badge: night+applied→'NIGHT — dimmed', night+not applied→'NIGHT — pending' (or not applied), day→'Day'. Never claim dimmed from clock phase alone.
- **settings-code-template-parity-3** (P2) guard_express help must not claim Guard-tab emotion picker
  - test: tests/webui/test_settings_registry.py: by_key('guard_express'); if fields lack emotions/order, help must not contain 'Guard tab' or 'eligible' picker claims; GET /settings assert setting-guard_express has enabled field only (no guard_express-emotions/order controls) unless product chooses to expose knobs.
  - fix: Honesty-only (faster): rewrite help to describe enabled toggle + defaults for pool/order; remove Guard-tab/picker claims and put-docstring bespoke-UI claim. Prefer later: add order choice + emotions multi-select fields and point help at Settings → Vision & guard.
- **settings-mobile-a11y-touch-2** (P2) Settings number/time/select: ≥16px text and touch-friendly size
  - test: tests/webui/test_settings_page.py (or test_settings_mobile_controls.py): GET /settings; quiet-minutes and night-volume-* present; assert shared class or CSS so number/time/select under settings do not ship font-size <16px with only padding:3px 6px — require font-size>=16px and min-height>=44 at least in @media max-width:600px for those controls.
  - fix: Add .setting-control (or similar) on settings number/time/select; style min-height 44px, padding >=8px 12px, font-size 16px (at least in mobile media); drop fragile sub-16px inline sizes. Keep desktop compact only if desktop rules explicitly smaller without breaking mobile.
- **glance-mobile-a11y-touch-3** (P2) Puppet contenteditable catalog-search font-size ≥16px
  - test: tests/webui/test_glance_mobile_editable_font.py: load style.css + glance HTML; assert .catalog-search rule (or mobile override) has font-size >= 16px; assert data-testid puppet-tts-input and express-catalog-filter remain contenteditable (live contract).
  - fix: Set .catalog-search { font-size: 16px; } globally or under @media (max-width: 600px) for .catalog-search, .puppet-tts-input. Keep min-height >=44px on mobile. Do not use maximum-scale=1.
- **settings-copy-ia-hierarchy-1** (P2) Retitle /settings hub: Behaviour is not the whole page
  - test: tests/webui/test_settings_page.py: GET /settings; assert H2 is hub title (e.g. contains Core / Settings and is not solely Behaviour-as-section-scope); all five SECTIONS labels present; settings-subnav active link for slug settings is not labeled solely 'Behaviour'; page does not present the same string as sole H2 scope and as one peer accordion among audio/vision/integrations/display.
  - fix: H2 → 'Settings — Core' (or Core config / plain Settings); SETTINGS_NAV link 'Core & behaviour' → 'Core'; keep accordion section label 'Behaviour' for that bucket only; optionally rename SETTINGS_NAV group if still too narrow. Update routers/settings.py docstring and tests pinning old Behaviour-only framing.

## Deferred
- glance-operator-safety-honesty-1: Active shows NOW / Awake while topbar is OFFLINE — Merged into glance-operator-safety-honesty-3 (live-link + lifecycle gating).
- glance-operator-safety-honesty-2: Guardian unknown is mapped to Active lifecycle — Merged into glance-operator-safety-honesty-3 (modeFromLive / resolve_live_mode).
- glance-code-template-parity-1: Overview strip and Active pad disagree on robot state — Merged into glance-operator-safety-honesty-3 (shared resolveRobotState).
- glance-code-template-parity-2: unknown lifecycle chip styled and empty-stated as Awake — Merged into glance-operator-safety-honesty-3 (chip class + empty/hint branches).
- glance-code-template-parity-3: NOW badge and Active · now for unknown/non-lifecycle states — Merged into glance-operator-safety-honesty-3 (badgeFor / modeFromLive).
- glance-copy-ia-hierarchy-1: Lifecycle labels disagree: idle vs awake vs unknown — Covered by shared label mapping in glance lifecycle honesty work item.
- glance-copy-ia-hierarchy-2: Four stacked not chatting / Active means chat messages — P3 scan friction; defer pure copy hierarchy after honesty fixes stabilize primary line.
- glance-mobile-a11y-touch-1: Sleep wake arm toggles stay ~32px tall on phones — P3 CSS specificity polish; non-blocking vs honesty defects.
- signals-operator-safety-honesty-2: Motor line shows Python None and never live-refreshes — Merged into signals-operator-safety-honesty-1.
- signals-copy-ia-hierarchy-2: Motor status prints Python None instead of operator language — Duplicate of motor None; merged into signals-operator-safety-honesty-1.
- signals-visual-layout-density-1: Ambient chart Y-scale leaves most of the plot empty — P3 visual density; data honesty OK; redesign yMax after functional pills fix.
- signals-mobile-a11y-touch-1: Chart window pills undersized and missing toggle a11y — P3 a11y polish; do after removing invalid 6 h pill.
- signals-mobile-a11y-touch-2: Window pill bar full rebuild drops focus after each pick — P3 focus management; pairs with pill a11y, not honesty-critical.
- settings-copy-ia-hierarchy-3: Integrations appears as accordion, settings page, and nav group — P3 naming collision; lower impact than quiet/night/guard honesty.
- settings-mobile-a11y-touch-1: Registry checkboxes and power radios below 44px touch targets — P3; labels mitigate; prioritize text inputs that also trigger iOS zoom.
- settings-code-template-parity-2: 2D HUD Display toggle is dead UI (default on, not on Signals) — P3 product choice (remove vs re-wire); blurb honesty fixed separately; avoid half-wiring without product decision.

## Implement results
### glance-operator-safety-honesty-3 → `fixed`
Unified glance lifecycle honesty: signals.current_state and guardian.state agree on 'unknown' when offline; resolve_live_mode/modeFromLive no longer treat missing/unknown as confirmed active; liveMode seed separated from panel default; badgeFor/modeStatusStrip gate 'now'; activeHint/empty/chip refuse bare Awake without confirmed lifecycle; overview onWs matches applyLiveFromPayload robotState expression.
- tests: python -m pytest tests/webui/test_glance_lifecycle_honesty.py -q --tb=short
- files: tests/webui/test_glance_lifecycle_honesty.py,reachy_subconscious_expression_app/webui/state_source.py,reachy_subconscious_expression_app/webui/routers/glance.py,reachy_subconscious_expression_app/webui/static/glance_mode.js,reachy_subconscious_expression_app/webui/templates/glance.html,reachy_subconscious_expression_app/webui/templates/_overview_strip.html,reachy_subconscious_expression_app/webui/server.py

### signals-operator-safety-honesty-1 → `fixed`
Signals ambient chip branches on amb.suppressed ('muted: conv active') without coercing null RMS to 0; motor SSR uses (current_primitive) or 'idle' so null never prints 'Motor: None', with Alpine motorPrim refreshed from /state subconscious on the 3s poll.
- tests: python -m pytest tests/webui/test_signals_ambient_motor_honesty.py -q --tb=short; python -m pytest tests/webui/test_signals_quicknav.py tests/webui/test_template_xdata_integrity.py tests/webui/test_mood_ui.py::test_signals_mood_card_renders_from_effective_mood_not_only_ws tests/webui/test_mood_ui.py::test_signals_page_ships_mood_seed_bootstrap -q --tb=short
- files: reachy_subconscious_expression_app/webui/templates/signals.html,tests/webui/test_signals_ambient_motor_honesty.py

### signals-operator-safety-honesty-3 → `fixed`
Removed invalid 6 h / s=21600 WINDOW_PILLS entry from ambient_chart.js (server rejects since_s>18000 with 422, does not clamp). Kept 5 h max at 18000, fixed misleading comment, added client MAX_SINCE_S clamp before history fetch. New contract tests assert pill bounds and persistent 422 for since_s=21600.
- tests: python -m pytest tests/webui/test_ambient_chart_window_pills.py -q --tb=short; python -m pytest tests/webui/test_ambient_chart_window_pills.py tests/webui/test_ambient_history_endpoint.py::test_history_endpoint_caps_since_s_at_five_hours -q --tb=short
- files: reachy_subconscious_expression_app/webui/static/ambient_chart.js,tests/webui/test_ambient_chart_window_pills.py

### signals-copy-ia-hierarchy-1 → `fixed`
Rewrote Signals blurb so ambient class thresholds are API-only (GET/POST /ambient_noise/thresholds) and 2D HUD points to Settings → Display; aligned antenna Setting help to the same truth (no Signals-tab threshold claim). New TDD suite test_signals_blurb_ia.py is green.
- tests: python -m pytest tests/webui/test_signals_blurb_ia.py -q --tb=short
- files: tests/webui/test_signals_blurb_ia.py,reachy_subconscious_expression_app/webui/templates/signals.html,reachy_subconscious_expression_app/webui/settings_registry.py

### settings-operator-safety-honesty-1 → `fixed`
Quiet mode Settings help no longer promises unconditional spoken critical delivery; it states critical still drains during quiet while spoken output requires Announcement TTS. Matching docstring honesty in notifications quiet routes and quiet.py. Added failing-then-green GET /settings honesty test.
- tests: python -m pytest tests/webui/test_settings_page.py::test_quiet_mode_help_honest_about_tts_gate -q --tb=short; python -m pytest tests/webui/test_settings_page.py::test_quiet_mode_help_honest_about_tts_gate tests/webui/test_settings_page.py::test_settings_page_renders_behaviour_section -q --tb=short
- files: tests/webui/test_settings_page.py,reachy_subconscious_expression_app/webui/templates/settings.html,reachy_subconscious_expression_app/webui/routers/notifications.py,reachy_subconscious_expression_app/notifications/quiet.py

### settings-operator-safety-honesty-2 → `fixed`
Night badge now claims 'dimmed' only when applied_phase==='night'; loads applied_phase from GET /night_volume; clock-night without apply shows 'NIGHT — pending'.
- tests: python -m pytest tests/webui/test_settings_page.py::test_night_volume_badge_dimmed_only_when_applied_phase_night -q --tb=short; python -m pytest tests/webui/test_settings_page.py -k night_volume -q --tb=short
- files: reachy_subconscious_expression_app/webui/templates/settings.html,tests/webui/test_settings_page.py

### settings-code-template-parity-3 → `fixed`
Honesty-only: guard_express help no longer claims Guard-tab emotion/order pickers; describes enabled toggle + default full pool/random. Put docstring no longer claims bespoke checkbox/order UI. Tests enforce field/help parity and Settings only exposes enabled.
- tests: python -m pytest tests/webui/test_settings_registry.py::test_guard_express_help_matches_exposed_fields tests/webui/test_settings_registry.py::test_guard_express_settings_page_exposes_enabled_only tests/webui/test_settings_registry.py::test_guard_express_partial_puts tests/webui/test_settings_registry.py::test_guard_settings_in_snapshot_with_defaults -q --tb=short
- files: reachy_subconscious_expression_app/webui/settings_registry.py,tests/webui/test_settings_registry.py

### settings-mobile-a11y-touch-2 → `fixed`
Settings number/time/select now use shared .setting-control with font-size 16px, min-height 44px, padding 8px 12px (including @media max-width:600px). Dropped fragile padding:3px 6px inline sizes on quiet-minutes, night-volume, and registry controls.
- tests: python -m pytest tests/webui/test_settings_page.py::test_settings_number_time_select_touch_friendly -q --tb=short; python -m pytest tests/webui/test_settings_page.py -q --tb=short
- files: tests/webui/test_settings_page.py,reachy_subconscious_expression_app/webui/templates/settings.html,reachy_subconscious_expression_app/webui/static/style.css

### glance-mobile-a11y-touch-3 → `fixed`
Raised .catalog-search to font-size 16px and min-height 44px so puppet TTS + express catalog contenteditable fields avoid iOS focus-zoom and meet touch targets; pytest pins CSS and live glance contenteditable contract.
- tests: python -m pytest tests/webui/test_glance_mobile_editable_font.py -q --tb=short
- files: tests/webui/test_glance_mobile_editable_font.py,reachy_subconscious_expression_app/webui/static/style.css

### settings-copy-ia-hierarchy-1 → `fixed`
Retitled /settings hub: H2 is 'Settings — Core', SETTINGS_NAV link/group is Core (not Behaviour-as-page-scope); Behaviour remains one of five accordion labels. Pytest asserts H2 hub framing, five SECTIONS labels, subnav not solely Behaviour, and H2 scope not colliding with a peer accordion.
- tests: python -m pytest tests/webui/test_settings_page.py::test_settings_hub_title_is_core_not_behaviour_scope -q --tb=short; python -m pytest tests/webui/test_settings_page.py -q --tb=short
- files: tests/webui/test_settings_page.py,reachy_subconscious_expression_app/webui/templates/settings.html,reachy_subconscious_expression_app/webui/server.py,reachy_subconscious_expression_app/webui/routers/settings.py

## Skeptic panel (as-run) → **post-follow-up closed**

The live workflow skeptics originally reported **pass_with_residuals** (signals
blurb not landed, offline WS gate incomplete, UAT_PLAN D4 overclaim, etc.).
**After the follow-up commit those P2 residuals are closed in code + tests.**

| Residual (as-run) | Post-follow-up |
|-------------------|----------------|
| Signals blurb Core & behaviour | **Fixed** — API-only thresholds; HUD → Display |
| Offline `lifecycleConfirmed` | **Fixed** — any `wsConnected === false` refuses NOW |
| `_wsEverOk` never set | **Fixed** — set on first WS message |
| UAT_PLAN D4 critical plays | **Fixed** — drains + Announcement TTS caveat |
| Topbar unknown as chip--awake | **Fixed** — neutral class for unknown |
| Signals `@destroy` | **Fixed** — `@alpine:destroy` |

**Still open (honest backlog, not false “fixed” claims):**

- External `USER_GUIDE.md` full rewrite (honesty **banner** added 2026-07-29)
- Per-toggle / guide-claim screenshot matrix
- 2D HUD product decision (remove vs re-wire)
- P3 polish: chart Y-scale, sleep-wake 44px, Integrations naming
- Re-capture PNGs so docs screenshots match post-honesty UI
- Optional runtime (Playwright) evaluation of Alpine honesty helpers

## Next iteration
1. Re-capture screenshots after UI changes.
2. Full USER_GUIDE rewrite to glance-first IA.
3. Re-run `/ui-screenshot-iterate` with optional guide-claim lens.
4. Product call on 2D HUD toggle.
