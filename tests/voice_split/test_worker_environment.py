"""Exercise the worker's environment policy at the real subprocess boundary."""

import json
import sys
import time

import pytest

from reachy_subconscious_expression_app.guardian.voice_process import VoiceProcess


_OBSERVE = """
import json
import os
from pathlib import Path
import socket
import sys

from reachy_subconscious_expression_app.behaviours import estop_latch, sleep_lock
from reachy_subconscious_expression_app.core import live_contracts, processing_scope

with socket.socket(fileno=int(sys.argv[2])) as channel:
    assert channel.recv(32768)
    receipt = {
        "estop": estop_latch.is_latched(),
        "sleep": sleep_lock.is_locked(),
        "guardian": live_contracts.read_guardian_state()["state"],
        "scope": processing_scope.current(),
        "haru": os.environ.get("REACHY_HARU_URL"),
        "tunnel": os.environ.get("REACHY_GPT_LIVE_TUNNEL_SOCKET"),
        "input": os.environ.get("REACHY_WAKE_AUDIO_DEVICE"),
        "token_matches": os.environ.get("REACHY_GPT_LIVE_BRIDGE_TOKEN") == "fixture-token",
        "environment_names": sorted(os.environ),
    }
    Path(sys.argv[1]).write_text(json.dumps(receipt))
    channel.send(b"{}")
    while channel.recv(32768):
        channel.send(b"{}")
"""


@pytest.mark.parametrize("bridge_enabled", ["0", "1"])
def test_voice_child_preserves_shared_configuration_without_provider_credentials(
    tmp_path, monkeypatch, bridge_enabled,
):
    settings = tmp_path / "settings.json"
    settings.write_text('{"processing_scope":"device"}')
    guardian = tmp_path / "guardian.json"
    guardian.write_text('{"state":"IDLE"}')
    estop = tmp_path / "estop.json"
    estop.touch()
    sleep = tmp_path / "sleep.json"
    sleep.touch()
    tunnel = tmp_path / "bridge.sock"
    for name, value in {
        "REACHY_GUARDIAN_STATE_FILE": guardian,
        "REACHY_ESTOP_PERSIST": "1",
        "REACHY_ESTOP_LATCH_FILE": estop,
        "REACHY_SLEEP_LOCK": "1",
        "REACHY_SLEEP_LOCK_FILE": sleep,
        "REACHY_PROCESSING_SCOPE": "cloud",
        "REACHY_USER_SETTINGS_FILE": settings,
        "REACHY_HARU_URL": "ws://127.0.0.1:12345/v1/dialogue",
        "REACHY_GPT_LIVE_ENABLED": bridge_enabled,
        "REACHY_GPT_LIVE_BRIDGE_TOKEN": "fixture-token",
        "REACHY_GPT_LIVE_TUNNEL_SOCKET": tunnel,
        "REACHY_WAKE_AUDIO_DEVICE": "fixture-input",
    }.items():
        monkeypatch.setenv(name, str(value))

    excluded = {
        "OPENAI_API_KEY", "CHATGPT_PRO_API_KEY", "REACHY_GPT_LIVE_API_KEY",
        "REACHY_OPENAI_REALTIME_KEY", "REACHY_LAN_PROXY_KEY_ENV", "LOCAL_LLM_KEY",
        "HF_TOKEN", "REACHY_TEST_SECRET", "REACHY_TEST_MIC_INJECT_DIR",
        "PYTHONPATH", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
    }
    for name in excluded:
        monkeypatch.setenv(name, "fixture-value")

    receipt_path = tmp_path / "receipt.json"
    worker = VoiceProcess([sys.executable, "-c", _OBSERVE, str(receipt_path)])
    worker.listener_factory("okay_nabu", lambda *_: None).start()
    try:
        deadline = time.monotonic() + 5
        while not worker.connected and time.monotonic() < deadline:
            time.sleep(.02)
        assert worker.connected, "fixture worker failed to report its environment"
        receipt = json.loads(receipt_path.read_text())
        names = set(receipt.pop("environment_names"))
        assert not names & excluded
        assert ("REACHY_GPT_LIVE_BRIDGE_TOKEN" in names) == (bridge_enabled == "1")
        assert receipt == {
            "estop": True,
            "sleep": True,
            "guardian": "IDLE",
            "scope": "device",
            "haru": "ws://127.0.0.1:12345/v1/dialogue",
            "tunnel": str(tunnel),
            "input": "fixture-input",
            "token_matches": bridge_enabled == "1",
        }
    finally:
        worker.close()
