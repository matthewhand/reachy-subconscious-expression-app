#!/usr/bin/env python3
"""Look-only prove for Issue #11: default=onboard → upgrade → status.

Uses a temp provider-mode file and temp TTS engine file unless --live.
Never prints secret values — env KEY NAMES, hostnames, and booleans only.

  python scripts/prove_provider_mode.py
  python scripts/prove_provider_mode.py --live   # mutates live state; then consider downgrade
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

# Repo root on sys.path when run as a script.
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


def _safe(obj):
    """Drop anything that looks like a secret before printing."""
    if isinstance(obj, dict):
        banned = {"key", "api_key", "token", "secret", "password", "authorization"}
        return {k: _safe(v) for k, v in obj.items() if str(k).lower() not in banned}
    if isinstance(obj, list):
        return [_safe(v) for v in obj]
    return obj


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--live",
        action="store_true",
        help="Write the real XDG provider-mode + tts-engine files (default: tmp)",
    )
    parser.add_argument(
        "--skip-upgrade",
        action="store_true",
        help="Only print status + look-only reachability (no mutation)",
    )
    args = parser.parse_args(argv)

    tmp = None
    if not args.live:
        tmp = tempfile.TemporaryDirectory(prefix="reachy-provider-mode-prove-")
        os.environ["REACHY_PROVIDER_MODE_FILE"] = str(
            Path(tmp.name) / "provider-mode.json"
        )
        os.environ["REACHY_TTS_ENGINE_FILE"] = str(Path(tmp.name) / "tts-engine.txt")
        # engines.ENGINE_CONFIG_FILE is bound at import; patch after import below.

    from reachy_subconscious_expression_app.conscious.conv_saas_upgrade_tool import (
        look_only_host_check,
        provider_status,
        upgrade_to_saas,
    )
    from reachy_subconscious_expression_app.tts import engines as tts
    from reachy_subconscious_expression_app.tts.engines import (
        NETWORK_KEY_ENV,
        NETWORK_URL_ENV,
        resolve_network_env,
    )

    if tmp is not None:
        tts.ENGINE_CONFIG_FILE = Path(tmp.name) / "tts-engine.txt"

    print("== default/status (before) ==")
    before = _safe(provider_status())
    print(json.dumps(before, indent=2, sort_keys=True))

    url = resolve_network_env(NETWORK_URL_ENV)
    key_set = bool(resolve_network_env(NETWORK_KEY_ENV))
    llm_url = (
        (os.environ.get("OPENAI_BASE_URL") or "").strip()
        or (os.environ.get("OPENAI_API_BASE") or "").strip()
    )
    print("== look-only reachability ==")
    print(json.dumps({
        "tts": {
            "env": NETWORK_URL_ENV,
            "url_set": bool(url),
            "key_env": NETWORK_KEY_ENV,
            "key_set": key_set,
            "probe": look_only_host_check(url) if url else {"ok": False, "reason": "empty_url"},
        },
        "llm": {
            "env": "OPENAI_BASE_URL",
            "url_set": bool(llm_url),
            "key_env": "OPENAI_API_KEY",
            "key_set": bool((os.environ.get("OPENAI_API_KEY") or "").strip()),
            "probe": look_only_host_check(llm_url) if llm_url else {"ok": False, "reason": "empty_url"},
        },
    }, indent=2, sort_keys=True))

    if args.skip_upgrade:
        if tmp is not None:
            tmp.cleanup()
        return 0

    print("== upgrade ==")
    after = _safe(upgrade_to_saas())
    print(json.dumps(after, indent=2, sort_keys=True))
    print("== status (after) ==")
    print(json.dumps(_safe(provider_status()), indent=2, sort_keys=True))
    print(
        "downgrade: python -c "
        "\"from reachy_subconscious_expression_app.conscious.conv_saas_upgrade_tool "
        "import downgrade_to_onboard; print(downgrade_to_onboard())\""
    )
    if tmp is not None:
        tmp.cleanup()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
