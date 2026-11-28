# Working on this repository

- Use a short-lived branch in a temporary worktree outside the shared checkout. Refresh from `origin/master` before testing and merging. Never discard someone else's edits, stash, or unique commits.
- Keep code and evidence private. Do not commit credentials, private addresses, device paths, captures, or recovery archives.
- Develop off-robot with synthetic inputs and mocked subprocesses, transports, and device calls. Use `core/ephemeral_paths.py` and `core/state_paths.py` for state paths; tests must not touch live state. No motion, live mic/camera, service restarts, deployment, or metered calls for source verification.

## Local gate (Python 3.12)

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install '.[dev,mcp]' -r requirements-dev.txt huggingface_hub
python -m playwright install chromium
python -m ruff check reachy_subconscious_expression_app
python -m pytest tests --tb=line -q --continue-on-collection-errors
```

Match `.github/workflows/off-robot.yml` by checking the installed `reachy_mini_apps` entry point with `python -I`. Report failures and dependency-gated skips separately; offline evidence is not SDK, hardware, or publication acceptance. See [DEVELOPER.md](DEVELOPER.md) for component and state conventions.

## WebUI

Start with [the mocked demo](docs/DEMO.md), not the live server. Keep previews and unavailable data labeled, preserve authentication and the e-stop affordance, and never send an action merely by opening a page. For UI changes use `tests/webui/` on phone, tablet, desktop and ultrawide layouts, including light/dark, keyboard and touch where applicable. Verify 44 px touch targets, visible e-stop, no horizontal overflow and no unexpected console errors. Real-device acceptance is separate; see [UAT](docs/UAT_PLAN.md).
