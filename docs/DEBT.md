# Code debt inventory

Updated: 2026-12-14  
Scope: production package + docs (not vendor, not test stubs).  

Severity:

| Level | Meaning |
|-------|---------|
| **high** | Misleading user-facing behaviour or correctness risk |
| **medium** | Design debt that will bite under load or growth |
| **low** | Stale comment, intentional stub, or documented WIP |

Actions: **fix** (implement), **delete** (remove residue), **leave** (intentional / out of scope).

---

| ID | Location | Severity | Summary | Action |
|----|----------|----------|---------|--------|
| M1 | `guardian/orchestrator.py` | medium | Was 8,445-line monolith | **mitigated (#486)**: extracted `guard_patrol.py`, `wave_tracking.py`, `verb_look_at.py`, `sleep_noise.py`, `subconscious_supervisor.py` mixins; facade now ~2,688 lines |
| M2 | `conversation/local_pipeline.py` & `webui/server.py` | medium | Large mixed modules | **mitigated (#486)**: extracted `llm_helpers.py`, `stt_client.py`, `llm_streaming.py`, `tts_streaming.py`, `turn_latency.py`, `local_connection.py`, `webui/schemas.py`, `webui/middleware.py`; `local_pipeline.py` ~1,561 lines, `webui/server.py` ~1,441 lines |
| M3 | `core/` & subpackage cycles | medium | `core/` and sibling subpackages had top-level import cycles | **fixed (#486)**: moved shared contracts (`core/sdk_limits.py`, `core/conscious_hook.py`, `rover/charge_session.py`), eliminated all 5 top-level 2-cycles and all top-level `core -> *` imports, enforced by `tests/unit/core/test_architecture_dag.py` |
| M4 | `pyproject.toml` Ruff gate | low | Previously only `F821, F601, F811` | **fixed (#486)**: tightened to `F, E7, E9` across `reachy_subconscious_expression_app`, `scripts`, `bin`, and `tests` |

## Explicit `TODO:` markers (4)

| ID | Location | Severity | Summary | Action |
|----|----------|----------|---------|--------|
| D1 | `agents/pending_runs.py` | medium | `append`/`remove` lack `flock` around RMW; concurrent conv submit + guardian remove can drop an entry | **fixed** 2026-07-09: exclusive flock on sibling `.lock` for all RMW |
| D2 | `agents/pending_runs.py` | medium | No max-age prune of stuck Hermes run IDs | **fixed** 2026-07-09: prune on read/append/remove; `REACHY_PENDING_AGENT_RUNS_MAX_AGE_S` (default 2h, `0` disables) |
| D3 | `conscious/conv_agent_tool.py` | medium | Two overlapping delegation tools: `delegate_to_agent` (blocking) vs `submit_agent_task` (async notify). No hard split; descriptions only | **collecting** — counters now record `blocking` / `async` / `sync_core` / `sync_secondary` (issue #45); consolidate after real sessions |
| D4 | `guardian/orchestrator.py` (Hermes poller) | low | Agent-run watcher polls Hermes every 15s; TODO for webhook/SSE if Hermes gains push | **leave** — do not build Hermes webhooks in this sweep |

---

## Half-reverted / stub-after-revert

| ID | Location | Severity | Summary | Action |
|----|----------|----------|---------|--------|
| D5 | `webui/routers/config_tabs.py` `/personas/active*` + `personas` `active_id` | high (was) | Separate active-mode persona store started then **scope-reverted**. Stubs claimed “in Settings”; UI `?for=active` click path reported success while nothing persisted; `active_id` used `getattr` on the **function** `current_persona` | **fixed** this pass: honest 400 stub, `active_id=None`, dead click JS removed, banner explains unavailable |
| D6 | `webui/templates/personas.html` `?for=active` | high (was) | Click-to-set secondary persona lied to operators | **fixed** this pass (banner only; no fake select) |
| D7 | `webui/server.py` `_FORM_EXEMPT_PATHS` `/personas/active/select` | low | Form-CSRF exempt still needed for any residual client; comment said `M??` | **fixed** comment; keep path in exempt set |

---

## Intentional product stubs (not bugs)

| ID | Location | Severity | Summary | Action |
|----|----------|----------|---------|--------|
| D8 | `guardian/orchestrator.py` `_handle_ha_assist_wake` | low | M64/M65: `ha_assist` mode selectable; stub WARNs + falls back to expressive_chat | **leave** until M65 |
| D9 | `guardian/wake_router.py` `ROUTE_HA_ASSIST` | low | Router constant for stub mode | **leave** |
| D10 | `webui/routers/config_tabs.py` wake mode docs; `wake_words.html` option text | low | UI correctly labels ha_assist as not available | **leave** |
| D11 | `core/capabilities.py` `HA_ASSIST_MODE_LABEL`, temp `HELP_WAKE_MODEL` / `GUARD_WAKE_MODEL` | low | Display + temporary ONNX bindings (`okay_computer`, `alexa`) until dedicated models | **leave** |
| D12 | Announcement TTS master gate (`tts/gate.py`, Voice tab WIP) | low | Default OFF; voices mismatch conversation agent | **leave** — Voice/Express audio UX owned elsewhere |
| D13 | `integrations/slack.py` `SLACK_APP_TOKEN` | low | Stored for future inbound/socket mode; unused for posting | **leave** (documented) |
| D14 | `subconscious/expression_llm.py` `noop_llm` | low | Injectable default stub — real HF path exists | **leave** |
| D15 | `conscious/movement_bridge.py` | low | Intentional MovementManager-shaped no-op bridge (single motor owner) | **leave** — not debt |

---

## Stale / misleading comments (cleaned or noted)

| ID | Location | Severity | Summary | Action |
|----|----------|----------|---------|--------|
| D16 | `narrator/broadcast.py`, `narrator/__main__.py` | low | Said “placeholder until M27 lands” after M27 live mood shipped | **fixed** this pass — narrator still uses STATUS.md discrete mood by design |
| D17 | `identity/personas.py` `persona_by_name` | low | Docstring implied `switch_to_persona()` exists | **fixed** this pass — aspirational tool called out |
| D18 | `webui/templates/personas.html` + skills (`handoff_to_persona.md`, `switch_persona_by_context.md`) | low | Mentions future `switch_to_persona` tool | **leave** skills; UI already says “future” |

---

## Legacy / back-compat (not cleanup targets)

| ID | Location | Severity | Summary | Action |
|----|----------|----------|---------|--------|
| D19 | `core/state_paths.py` `/tmp/reachy-*` migrate | low | One-shot legacy path copy | **leave** — do not touch path registry (other agent) |
| D20 | `guard/boot.py` legacy on/off tokens | low | Pre-tri-state boot files still parse | **leave** |
| D21 | `notifications/*` `REACHY_NOTIFY_ANIM_OFF`, single-desire returns | low | Operator escape hatches / test compat | **leave** |
| D22 | `behaviours/antenna.py` unused `rng` param | low | Signature back-compat | **leave** |
| D23 | `expression/primitives.py` `recent_history` unused | low | Reserved API surface | **leave** |

---

## Recommended follow-ups

1. ~~**D1+D2** flock + age prune~~ — **done** 2026-07-09.
2. ~~**M1/M2/M3/M4** macro decomposition, DAG enforcement, & Ruff tightening~~ — **done** 2026-12-14 (#486).
3. **D3** — counters now record all four tools (issue #45). After real sessions, read `agent-tool-usage.json` then consolidate (#301).
4. **D5 full product** — if secondary active-mode persona is still desired, re-implement persistence + Settings wire-up; until then keep stubs honest (done).
5. **D8 M65** — real HA assist pipeline behind `_handle_ha_assist_wake`.
6. **D4** — only if Hermes adds webhooks; polling is fine for now (#311).
7. **D12** — announcement TTS vs conversation voice alignment — see `docs/VOICE_UNIFICATION.md` (#312).

---

## This-pass cleanups (applied)

- Honest `/personas/active` stubs; no fake Settings claim; select returns 400.
- Removed lying `?for=active` row-click JS; banner states feature unavailable.
- `active_id=None` (no getattr-on-function residue).
- Clarified narrator mood comments vs live M27.
- Clarified `persona_by_name` / `switch_to_persona` docs.

Out of scope for the initial inventory pass: Hermes webhooks, ephemeral path registry, Express/Animation audio UX mass-edits. (D1/D2 pending_runs flock + prune done later — see table.)
