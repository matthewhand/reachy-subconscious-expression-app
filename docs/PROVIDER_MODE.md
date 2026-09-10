# Provider mode: onboard default, SaaS upgrade (Issue #11)

Fresh/default config uses **onboard** (local) providers for LLM, TTS, STT,
and object detection. No network SaaS is required to boot basic features.

Persisted state lives at `~/.local/state/reachy/provider-mode.json`
(override with `REACHY_PROVIDER_MODE_FILE`). The file stores **no secrets**
— env KEY NAMES, hostnames, and non-secret instructions only.

## Agent tool

Folded conversation sessions install `provider_mode`:

| `mode` | Effect |
| --- | --- |
| `upgrade` | Switch each feature that is **configured and look-only reachable** to network SaaS. Missing/unreachable features stay onboard and are reported. No silent half-upgrade. |
| `downgrade` | Restore onboard defaults (piper TTS, huggingface LLM). |
| `status` | Per-feature dict plus overall mode (`onboard` / `mixed` / `saas`). |

Call from Python (no conv session required):

```python
from reachy_subconscious_expression_app.conscious.conv_saas_upgrade_tool import (
    upgrade_to_saas, downgrade_to_onboard, provider_status,
)
provider_status()
upgrade_to_saas()          # look-only TCP; never sends HTTP or auth
downgrade_to_onboard()     # revert
```

Scripted prove (tmp state by default; look-only host checks):

```bash
python scripts/prove_provider_mode.py
```

## Per-feature behaviour

- **TTS** — needs `REACHY_TTS_NETWORK_URL` + `REACHY_TTS_NETWORK_KEY`. On
  success: `set_selection("network")`, Breeze model hint via
  `REACHY_TTS_NETWORK_MODEL` if set else session env + persisted hint
  `breeze`, sarcastic style via `REACHY_TTS_NETWORK_INSTRUCTIONS` (session
  env + persisted companion field). Do not put keys in git or the
  provider-mode file.
- **LLM** — needs `OPENAI_BASE_URL` (or `OPENAI_API_BASE`) + `OPENAI_API_KEY`,
  or an explicit `CONVERSATION_BACKEND=gemini`. Desired backend is persisted
  and applied for the process. Folded conv currently re-reads env at session
  start; a **live realtime switch may need a process/session restart**.
  LiteLLM catalog is not changed. `CONVERSATION_BACKEND=openai` without a
  base URL is refused (this tree is LiteLLM-only; no implied
  `api.openai.com`).
- **STT** — **deviation:** no SaaS STT target in tree. Stays onboard
  (wake-word / on-device). Reported on every upgrade/status.
- **detect** — **deviation:** Haar/YOLO local only; no SaaS detect target.
  Stays onboard. Reported on every upgrade/status.

## Downgrade / revert

`provider_mode` with `mode=downgrade` (or `downgrade_to_onboard()`):

1. TTS engine back to piper (`DEFAULT_ENGINE` via `set_selection`).
2. Clears the sarcastic network-instructions override from provider-mode
   and, if this process applied it, from session env.
3. LLM preference restored to huggingface.
4. STT and detect remain onboard (they never left).
