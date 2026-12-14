# Notes for agents working on this repo

Keep this short. Details live in `docs/` and `DEVELOPER.md`.

## Rules that always apply

- Never commit secrets, LAN addresses, personal hostnames, or device home paths in commits, issues, PRs, or screenshots.
- One REQ issue (Intent / Success / Constraints / Owner) before each PR or epic; commit small, on `feat/wave-to-chat`.
- Never touch the user's own checkout. Never wake the robot, play audio or record the room mic to test something.
- Tests must not read or write the real state dir (`tests/conftest.py` redirects it).

## Web UI test standard (issue #68)

Every UI change checked at these viewports, in a real headless browser:

| Device class | Viewport |
|---|---|
| Phone | 320x537 (Galaxy S10e), 360x800, 390x844 |
| Tablet portrait | 768x1024 |
| Tablet landscape | 1024x768 |
| Laptop (tightest) | 1280x720 |
| Desktop | 1920x1080 |
| Ultrawide | 2560x1080 |

Per viewport: no console errors, no horizontal overflow, E-STOP on screen, main controls reachable.
Screenshots: dark theme + one light shot. Mask camera area; keep LAN/tokens/paths out.
Reference test: `tests/webui/test_workspace_ui_68.py` (run with `PYTHONPATH=<playwright install> pytest`).
Issue #69: phone tap targets ≥44px; real touch events (CDP `Input.dispatchTouchEvent`);
no non-GET requests on page load (`test_workspace_phone_69.py`).

## Offline-only policy

- No robot motion/audio/mic access in tests or CI.
- No HAOS restarts, dashboard edits, or package installs.
- Hardware acceptance gates are owner-only decisions.