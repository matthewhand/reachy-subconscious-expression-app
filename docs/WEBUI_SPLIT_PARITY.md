# WebUI split coverage register

Use `/companion` for daily tasks, `/workbench/studio` for creative work and
`/workbench/operations` for diagnostics and administration. `/workbench` opens
Operations. The default `/` still points to `/glance` unless the server sets
`REACHY_WEBUI_HOME=companion`. An explicit `/?mode=…` keeps the Classic view.
All three share the same server and permissions. The **Classic**
link opens `/glance`. Keep the classic pages in service while the workflows
below depend on them.

The tables distinguish features in the split pages from links into existing
tools. A link preserves access. It does not demonstrate that the linked tool
works on the robot. Section names below are URL suffixes under each heading.

## Companion — `/companion`

| Section | In Companion | Retained destination and boundary |
| --- | --- | --- |
| Home | Guardian state, wake and quiet status, voice routing, quiet interval | `/glance` for the live stage, camera and 3D swap, sensor strip, volume and announcement controls. The home photo is static. |
| `talk` | Start or block calls, allow calls, set speaker volume, inspect voice and persona | `/glance?mode=active` for the full Active panel. `/wake_words` for model routing. Opening Talk must never start a conversation. |
| `rest` | Sleep, timed rest, wake without a call, listening switch and quiet interval | `/glance?mode=sleep` for the wake pad and persona picker. `/wake_words` for arming individual models, default word and actions. |
| `watch` | Guard state and explicit start or exit | `/glance?mode=guard` for viewer, tracking, patrol, pan and pitch. `/settings#guard-gallery-browser` for saved frames, pins and panoramas. The split page leaves the stream closed. |
| `direct` | Statue, Animated and motor rest. Animated can mute the speakers. | `/glance?mode=puppet` for Speak and replay, joint controls, simulations and Moves. Classic also retains reset head, stand, animation filters and playback. |
| `activity` | Recent mode, wake and quiet events and expression history | `/diary` for the complete diary UI. Operations Events links to signals and history. |
| `routines` | Night volume, Sunday extension and quiet notifications | `/schedule` opens the Classic calendar over an explanatory page. Apply writes the night-volume window. Guard bands remain proposals. |

## Studio — `/workbench/studio`

| Section | In Studio | Retained destination and boundary |
| --- | --- | --- |
| Home | Current persona, default profile and cover | Default settings can differ from the active call. |
| `voices` | Edit the default voice profile, review inheritance and restricted choices | `/voice` and `/backends` for engine selection, preview, dependencies and provider configuration. Per-mode and per-wake profile overrides take precedence. |
| `personas` | Preview and select a persona | `/personas` for the full library. Applying a choice may also update the announcement voice. |
| `expressions` | Search emotions and dances, filter by mood, save a local shortlist | Follow Direct → Puppet → Moves for playback. Shortlisting must never enqueue motion. |
| `poses` | Choose a browser-local cover from static pose references | Direct → Puppet retains motor controls. A cover change cannot set a robot pose. |
| `prompts` | Compare stock Chat and Express instructions, draft and apply edits | `/prompts` retains the existing editor. Keep drafts private on shared browsers. |
| `audio` | Inspect sound cues and change the pick filter | `/animation_audio` retains the master and individual cue toggles. |
| `intros` | Set the notification gesture mode | Future notifications use the selection. This is separate from notification delivery, quiet mode and the expression switch. |

Studio saves drafts per browser tab. Applying settings uses a fresh comparison,
then a write and readback. The existing endpoints do not provide an atomic
compare-and-swap. A concurrent edit can still race the write.

## Operations — `/workbench/operations`

| Section | In Operations | Retained destination and boundary |
| --- | --- | --- |
| Home | Filtered activity timeline and voice routing summary | `/workspace` retains the multi-pane conversation, inspector, controls, camera, Score, ambient face and Lab. |
| `voice` | Recent turns and audio health counters | `/settings`, `/wake_words` and `/voice` for changes. Studio handles the default profile. |
| `services` | Health snapshot, last service attempts and configured routes | `/health/panel`, `/status` (also `/services`) and `/backends`. Refresh must not run probes. Configured routes alone do not show availability. |
| `events` | Time window, filters and recent activity | `/signals`, `/diary` and Companion Activity. There is no guaranteed tool-call feed. |
| `settings` | Directory of existing settings | `/settings` retains audio, scope, vision, behaviour, power, integrations and display. Also links to voice, identity, schedule and extension tools. |
| `tools` | Directory of tools, skills, agents and API references | `/tools`, `/skills`, `/integrations`, `/docs`, `/redoc`. Admin links to `/agents` and `/mcp_bridges`. API documentation uses FastAPI’s default hosted assets. The explorer can issue live requests. |
| `security` | Access guidance and links to Watch, settings and integrations | Admin links to `/credentials` and `/mcp_bridges`. Credentials stay in existing admin views. |
| `lab` | Experiment directory and action warnings | `/lab`, `/lab/deck`, `/lab/rhythm`, `/lab/moodpad`, `/lab/copilot`. These experiments include live controls. |

## Bookmarks, permissions and checks

- Existing redirects pin the Guard view from `/guard` and Puppet from
  `/express` or `/motors`. `/overview` opens Glance and `/behaviours` opens
  Settings. The four pinned Companion links also request `density=operate`.
  The default compact kiosk can hide the wake pad, Puppet, Guard stream and
  pitch controls. Density changes presentation. A pinned panel describes a
  view, never proof of the current mode.
- Classic retains notification acknowledgement, the calendar and the separate
  motor re-enable control when E-stop is latched. Some controls depend on the
  current state, display preferences and screen size.
- In enforce mode the split pages require Family access. With separate Family
  and Admin credentials, Family sees access guidance instead of links to the
  three Admin pages. The server checks permissions independently. Admin also
  protects sensitive actions on Family pages, including changing models,
  installing voice dependencies, saving network voice or vision configuration
  and writing integration secrets. A single shared token can grant both roles.
- Hang up and motor E-stop are separate explicit actions throughout the split.
  A request acknowledgement does not prove a stop. Browsing, opening a view,
  reconnecting or changing themes must not trigger motion, media, probes or
  settings writes. The split shell depends on a state socket and read-only
  snapshots, which can include private data even when the UI hides it.
- Opening Classic can display recent frames, saved thumbnails or the Guard
  stream if Guard is already engaged. The full Guard view automatically
  requests that stream in the engaged state. The settings gallery can load
  saved images. Workspace starts with live viewing off. These links leave the
  split UI. No camera or audio was used to verify them.
- Run `python3 -m pytest -q tests/webui/test_split_parity.py` offline. The test
  follows rendered split anchors from Companion under both roles, inventories
  registered WebUI HTML destinations and Settings, checks the gallery link and
  four pinned panels, and verifies redirects and Family denials. It does not
  follow links into live views. The browser matrix separately checks responsive
  visibility and request behavior against fixtures.
- This register covers navigation and implementation scope. It does not certify
  every Classic interaction, service availability, real-device behavior or
  deployment. Hardware acceptance remains with the owner.
