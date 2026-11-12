# DEVELOPER

**Operator truth for “what ships today”:** root `STATUS.md` and `docs/UAT_PLAN.md`
(updated 2026-07-29). Prefer those over older narrative in external
`reachy-boot/USER_GUIDE.md` (which carries an IA honesty banner).

## Repo layout (high level)
- `reachy_subconscious_expression_app/` — package (guardian, subconscious, conscious, webui, tts, expression, …)
- `docs/` — operational modes, state machine, ephemeral paths, debt, voice unification, UI/UX report, UAT, screenshot-iterate report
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

## Chat LLM fallback
`LOCAL_LLM_FALLBACK_MODEL` (default unset = primary-only retry). Example:
`gemini-3.5-flash-lite` on the same LiteLLM URL (median first token ~0.95 s).
Do not use the `auxiliary` alias, and do not use `gemini-3.1-flash-lite`
(20–33 s stall).

## Env overlay
Committed placeholders: `.env.example`. The live robot `.env` is not in git.
LAN-only services (HA, Hermes, F5, MQTT, remote STT/TTS, diarize) stay unset
until configured — no private IPs in the tree. OpenAI-compatible cloud
defaults to `https://api.openai.com/v1`; lan/device scopes fail closed if
the LAN proxy URL is missing.

## Processing scope
`processing_scope` in user-settings (`device` / `lan` / `cloud`, default
`cloud`). Central resolver: `core/processing_scope.py`. See
`docs/PROCESSING_SCOPE.md`. Live on the next STT/LLM/TTS/expression/MCP
call. Hugging Face / Gemini / OpenAI realtime backend class still
switches at the next conversation.

## Pipecat voice modes (optional)

Unset `REACHY_PIPECAT_ENABLED` = off (no behaviour change). Setting
`voice_mode` (`local` / `pipecat_fast` / `diarize`) plus the
`set_voice_mode` tool selects the path; no keyword matching. Fast path
is SmallWebRTC (`aiortc` extra `[webrtc]`) against
`REACHY_PIPECAT_URL=http://<pipecat-host>:8186`. Conversations await
ready (`REACHY_PIPECAT_READY_TIMEOUT_S`, default 5 s).
`REACHY_PIPECAT_FALLBACK` is `none` by default (unset = none): if the
fast path is down, log ERROR, set `voice_path=pipecat_unavailable` on
`/routing` and `/state`, and do not run local STT/LLM/TTS. Set
`REACHY_PIPECAT_FALLBACK=local` only when you want the optional spoken
fallback. `lan` / `device` scopes treat that hop as cloud egress unless
`REACHY_PIPECAT_LAN_ONLY=1` (only after verifying the server uses
LAN-only models). Diarize mode uses
`REACHY_DIARIZER=moss` (LiteLLM `moss-diarize` batch) or `nemo`; if that
backend is down the mode says so and does not fall back to plain STT.
See `docs/pipecat-integration.md`. Loopback mock:
`python scripts/pipecat_mock_server.py`.

## Live NeMo diarize (optional)
Unset `REACHY_DIARIZE_DISCOVERY_URL` = off (no behaviour change). Gate:
`conversation.live_diarize.diarize_enabled()` (env flag AND
`processing_scope`: off in `device`; `lan` needs a LAN URL). Example: `http://<diarize-host>:7861/connect`. Moss
STT still owns turn text/timing; NeMo only supplies a `Speaker N:` prefix
from the latest final. Do not install `pipecat-ai` on the Pi 5 (see
`docs/LIVE_DIARIZE.md`). Never commit a LAN host. The web UI must not
open this socket.

## Tests

From the repository root, run the same static check as the off-robot workflow.

```bash
python -m ruff check reachy_subconscious_expression_app
```

A clean source tree passes. The check rejects undefined names, repeated
literal keys and unused redefinitions in production code. The broader
pytest baseline and its optional dependencies are tracked in issue #44.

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


### WebUI authorization

With `REACHY_AUTH_MODE=enforce`, use an `Authorization: Bearer` header with
the configured family or admin token to read `/api`, `/state`, `/transcript`,
operator settings and status. Both WebSocket feeds check authorization before
accepting the connection. Use `/health` for an unauthenticated liveness probe.
The home redirect, static assets, robot mesh index and vocabulary and
primitive catalogs are public.
