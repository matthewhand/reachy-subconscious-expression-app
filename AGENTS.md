# Notes for agents working on this repo

Keep this short. Details live in `docs/` and `DEVELOPER.md`.

## Rules that always apply
- Private repo only. No secrets, LAN addresses or device home paths in commits, issues, PRs or screenshots.
- One REQ issue (Intent / Success / Constraints / Owner) before each PR or epic; commit small, on `feat/wave-to-chat`.
- Never touch the user's own checkout. Never wake the robot, play audio or record the room mic to test something.
- Tests must not read or write the real state dir (`tests/conftest.py` redirects it).

## Web UI test standard (issue #68)
Every UI change is checked at these viewports, in a real headless browser:

| Device class | Viewport |
|---|---|
| Phone | 320x537 (Galaxy S10e, the smallest real one), 360x800 and 390x844 |
| Tablet portrait | 768x1024 |
| Tablet landscape | 1024x768 |
| Laptop (tightest case) | 1280x720 |
| Desktop | 1920x1080 |
| Ultrawide | 2560x1080 |

For each viewport: no console errors, no horizontal overflow, E-STOP on screen, and the main controls reachable.
Screenshots are dark theme, plus one light-theme shot. Mask the camera area, and keep LAN addresses, tokens and home paths out of them.
Reference test: `tests/webui/test_workspace_ui_68.py` (run with `PYTHONPATH=<playwright install> pytest`; set `REACHY_UI_SHOTS=<dir>` to write screenshots). It answers every non-GET request itself, so it cannot move a motor.
Also required (issue #69): phone tap targets are at least 44 px; swipes are tested with real touch events (CDP `Input.dispatchTouchEvent`), because a touch pan cancels pointer events; and opening any page (`/workspace`, `/glance`, `/lab`) must send no non-GET request (`test_workspace_phone_69.py`). Camera capture (`POST /camera/capture`) only ever follows an explicit tap.
A headless pass is not a sign-off: say so, and have the UI checked on a real phone and desktop.

## Web UI map
- `/glance` operating-mode page and `/lab` stay as they are. `/workspace` is the pane workspace (`webui/static/workspace.{js,css}`, `templates/workspace.html`, `routers/workspace.py`).
- `/events` is the read-only timeline behind the Score pane (`webui/events.py`). It is family tier like `/transcript`. Add new feeds there, never a new unauthenticated endpoint.
- Panes that are not backed by a real feed must say `preview`.
- Camera pane (`/workspace` Camera) is the camera dashboard (issues #100 / #103 / #105 / #107): mode + torque, Statue peek numbers, stage-1 gate heartbeat/knobs (or n/a), torso-first tracking knobs, Guard Slack image status, and a short Rest control (`POST /statue_rest`). Live video is `object-fit: contain` inside its leftover box; stat rows are never partly cut; off-state footer sits under the stats. Viewport check: `tests/webui/test_camera_dash_ui_107.py` (320x537, 360x800, 390x844, 768x1024, 1280x720 operator + everything, 1920x1080, live off + live on, plus one light shot). Placeholder frame only; a headless pass is not a sign-off.
- Schedule (`/schedule` and the topbar calendar modal): Quiet lane is the quiet-hours / night-volume window (single store). Apply posts start/end only and must not overwrite `volume_pct`. Viewport check: `tests/webui/test_schedule_ui_123.py` (320x537, 360x800, 390x844, 768x1024, 1024x768, 1280x720, 1920x1080, 2560x1080, dark plus one light). Synthetic night-volume only; a headless pass is not a sign-off.
