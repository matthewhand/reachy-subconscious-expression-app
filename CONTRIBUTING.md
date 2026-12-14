# Contributing

Thank you for helping improve `reachy-subconscious-expression-app`.

## Development Setup (Python 3.12+)

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev,mcp]' -r requirements-dev.txt huggingface_hub
python -m playwright install chromium
```

For a quick hardware-free UI preview without installing dev extras:

```bash
python -m pip install .
python -m reachy_subconscious_expression_app.webui --demo
```

## Offline Verification Gate

All pull requests must pass the offline lint and test suite with zero robot motion, audio playback, or microphone capture:

```bash
python -m ruff check reachy_subconscious_expression_app scripts bin
python -m pytest tests -q --continue-on-collection-errors
```

`tests/conftest.py` redirects ephemeral and persistent state paths into temporary directories so tests never touch live robot state.

## WebUI Viewport & Touch Standard

Every WebUI change must pass Playwright checks (no console errors, no horizontal overflow, E-STOP visible, primary controls reachable, and ≥44 px phone touch targets) across:

- **Phone:** `320x537`, `360x800`, `390x844`
- **Tablet:** `768x1024`, `1024x768`
- **Laptop / Desktop / Ultrawide:** `1280x720`, `1920x1080`, `2560x1080`

Mask any camera stage area in screenshots and ensure dark and light themes remain legible.

## Workflow & Hygiene Rules

1. Open or reference a scoped REQ issue (`Intent / Success / Constraints / Owner`) before submitting a PR.
2. Keep commits focused and small.
3. Never commit secrets, API tokens, RFC1918 LAN IP addresses, personal hostnames, or device home paths.
4. Hardware acceptance gates on physical Reachy hardware are maintainer-supervised only.
