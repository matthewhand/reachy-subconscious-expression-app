# DEVELOPER

**Operator truth for “what ships today”:** root `STATUS.md` and `docs/UAT_PLAN.md`
(updated 2026-07-29). Prefer those over older narrative in external
`reachy-boot/USER_GUIDE.md` (which carries an IA honesty banner).

## Repo layout (high level)
- `reachy_subconscious_expression_app/` — package (guardian, subconscious, conscious, webui, tts, expression, …)
- `docs/` — operational modes, state machine, ephemeral paths, debt, voice unification, UI/UX report, UAT, screenshot-iterate report
- `docs/qa/3d-avatar-open-swarm-review.md` — look-only 3D stack / animation / mix-and-match notes for an open-swarm avatar theme (`docs/adr/0001-open-swarm-3d-avatar-theme.md`)
- `tests/` — unit + webui; hermetic via `tests/conftest.py` (tmp paths, announce marker isolation)
- `systemd/` — unit examples for guardian + webui
- `.grok/workflows/` — multi-agent workflows (e.g. `ui-screenshot-iterate`)

## Services
```bash
sudo systemctl restart reachy-subconscious-webui    # dashboard only
sudo systemctl restart reachy-subconscious-guardian # motors + conv + wake
# daemon first if motor slot sticky:
sudo systemctl restart reachy-mini-daemon.service && sleep 15
sudo systemctl restart reachy-subconscious-guardian.service
```

## Ephemeral paths
Live IPC defaults live under `/tmp/reachy-*` (tmpfs). Do **not** invent new hard-coded paths.

- Catalog: `docs/EPHEMERAL_PATHS.md`
- Registry helper: `core/ephemeral_paths.path_for(name)` (env then default)
- Call sites should resolve via `path_for("…")` or canonical helpers that already do (`live_contracts.*_file()`, `announce_marker_path()`, `motor_lock`, …)
- Activity chip marker: `core/announce_marker` / `REACHY_ANNOUNCE_MARKER_FILE`
- Persistent state: `core/state_paths.persistent_path` → XDG `~/.local/state/reachy/`

Prefer env overrides in tests (`monkeypatch.setenv` **before** first resolve, or `monkeypatch.setattr` on module path constants) rather than writing the live `/tmp` defaults.

## Audio layers (do not conflate)
1. Conversation realtime voice — chat backend  
2. Announcement TTS — `tts/gate` + engines (default OFF)  
3. Animation SFX — `expression/animation_audio` + `play_move(sound=)`  

## Tests
```bash
# from repo root
/venvs/apps_venv/bin/python -m pytest tests/unit/core/ tests/webui/test_ux_audio_express.py -q
# live slug gates (fast fake registry)
/venvs/apps_venv/bin/python -m pytest tests/webui/test_live_slug_gates.py -q
```
`pythonpath = ["."]` in `pyproject.toml`; empty `tests/__init__.py` packages for imports.

## Commits
Split by theme; no mega-commits. Test gate before considering a change done. No force-push to master without explicit approval.

## Remotes
- `github` → GitHub  
- `hf` → Hugging Face Space  
There may be no `origin` alias on this host.
