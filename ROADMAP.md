# ROADMAP

## Now

1. **WebUI makeover** (`feat/webui-makeover`, **not pushed**) — Simple kiosk default, Wake-up toggle, look-at one-shot, live camera poster. Stay on this branch.
2. **Conversation actually live** — HF realtime `session.update` has been aborting; hook now retries a dead session. LiteLLM classify is 401. Confirm `/transcript` after a real session, not just `POST /simulate/text` `{ok:true}`.
3. **Guide-aligned capture matrix** — Playwright beyond one PNG per tab.
4. **D3 consolidate** — after live `agent-tool-usage.json` counts.
5. Voice Phase 3 only when chat/announce parity criteria are met (WIP banner stays).

## Next

5a. **Device sleep/stop without a tool call** — Qwen3-0.6B on the A72
    often fails to call tools (25-tool prompt: no calls; 5-tool: only
    sometimes). There is no working non-LLM fast path: the wake-word
    `stop` detector does not end a local-pipeline turn (listener hook
    still unwired, M8), and the pipeline always sends the transcript
    to the LLM. Do **not** add keyword matching on the chat text.
    Next step is to wire the existing stop-word hook and a dedicated
    sleep voice path that is not transcript keyword matching.
6. **2D HUD product decision** — remove dead Settings → Display toggle **or** re-attach schematic to Signals.
7. M65 HA Assist — real pipeline for `ha_assist` wake mode (if still product-desired).
8. Optional: secondary active-mode persona (D5 full product) only if operators still want it.
9. P3 polish from honesty pass: ambient chart Y-scale density, sleep-wake 44px targets, Integrations naming collision.

## Later

10. Daemon 50 Hz control loop has no supported rate knob; revisit if upstream adds one.
10a. **#41 leftover** — guardian-state publish is still a full overwrite. Same-process writers share ``_GUARDIAN_STATE_LOCK``; a cross-process merge-under-flock (so a concurrent publish cannot drop ``guard_mode_engaged``) is not in the verb-queue cap PR.
10b. **#36 leftover** — ``POST /voice/deps/install|uninstall`` still waits on the POST (now off the loop via ``to_thread``). A ``202`` job + progress endpoint is a UI change, not this freeze fix. Same-query concurrent ``/look_at`` can still cross; a guardian-echoed request id is the next step.
10c. **#36 leftover** — ``_camera_mjpeg_generator`` is a sync iterator with ``time.sleep(0.15)``. It is not an ``async def`` (out of the #36 source-contract). Moving it to ``iterate_in_threadpool`` is a separate stream-ownership change.
10d. **#38 leftover** — Copilot ``guard_window`` has no live endpoint (the schedule page is still proposed). A real guard-hours write is a product decision, not this honesty fix.
10e. **#43 leftover** — a per-label confidence floor (instead of a name list) and dropping Haar from the patrol decision path are product decisions, not this evidence-store / face-pitch fix.
10f. **#46 leftover** — idle 10 Hz subconscious tick still has no mtime gate; ``/camera/detections`` still runs Haar in the WebUI process. Ambient history is now time-windowed (1 h); the 6 h / 24 h chart pills still request more than the retained window.
11. Hermes webhook path if Hermes adds push (debt D4).
12. Remove Voice WIP banner when Phase 3 criteria in `VOICE_UNIFICATION.md` are met.
13. Full USER_GUIDE prose rewrite (banner + retired-tab sweep landed 2026-08-13).

## Done (selected)

- Split conscious / subconscious / guardian
- Guard mode + privacy stream gate
- Notification quiet / silent / batch
- Live vs Settings IA slim Live pages (`/glance` home)
- Animation audio policy + dual-audio chrome (2026-07-09)
- Announcement TTS gate WIP default OFF (2026-07-09)
- Voice unification Phase 1 (persona map + soft network prefer + matrix)
- Voice unification Phase 2 production (persona switch voice file, loud-notify resolve, system-capability default-persona policy) — 2026-07-10
- Sound-at-a-glance operator UX (`announce:` / `sfx:` layers)
- **Git push auth** restored via `gh` HTTPS (2026-07-29)
- **USER_GUIDE glance-first banner + retired Live-tab shots** (`reachy-boot`, 2026-08-13)
- **Topbar LIVE badge** — Alpine `init()` bind + `/ws/state` `queue` (`c2787e6`, 2026-08-13)
- **Guide screenshots recaptured LIVE** (`reachy-boot` `9b63410`)
- **Screenshot-iterate honesty pass** — lifecycle/Signals/Settings honesty + TDD (2026-07-29; `docs/UI_SCREENSHOT_ITERATE_LATEST.md`)
- **Look-at one-shot** — `POST /look_at` free-text / allow-list; YOLO-World if weights on disk (2026-08-14)
- **Simple kiosk live camera** — `/camera/latest.jpg` over stale gallery (2026-08-14)
- **Sleep Wake-up Off/On** + antenna deadband in git (`bf33875`; live after guardian restart)
