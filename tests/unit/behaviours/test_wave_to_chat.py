"""wave_to_chat persistent config (issue #48)."""

from __future__ import annotations

import json

from reachy_subconscious_expression_app.behaviours import wave_to_chat as w


def test_defaults_when_missing():
    assert not w.WAVE_TO_CHAT_FILE.exists()
    cfg = w.config()
    assert cfg == w.DEFAULTS
    assert cfg.enabled is True and cfg.cooldown_s == 30.0 and cfg.min_waves == 2
    assert w.enabled() is True


def test_roundtrip_and_partial_update():
    assert w.set_config(enabled=False, cooldown_s=12, min_waves=3)
    assert w.config() == w.WaveConfig(False, 12.0, 3)
    assert w.set_config(enabled=True)
    assert w.config() == w.WaveConfig(True, 12.0, 3)
    on_disk = json.loads(w.WAVE_TO_CHAT_FILE.read_text())
    assert on_disk == {"enabled": True, "cooldown_s": 12.0, "min_waves": 3}


def test_bad_values_rejected_and_file_untouched():
    assert w.set_config(cooldown_s=5)
    before = w.WAVE_TO_CHAT_FILE.read_text()
    assert w.set_config(cooldown_s=-1) is False
    assert w.set_config(min_waves=0) is False
    assert w.set_config(min_waves=99) is False
    assert w.set_config(cooldown_s="abc") is False
    assert w.WAVE_TO_CHAT_FILE.read_text() == before


def test_corrupt_file_reads_defaults():
    w.WAVE_TO_CHAT_FILE.parent.mkdir(parents=True, exist_ok=True)
    w.WAVE_TO_CHAT_FILE.write_text("{not json")
    assert w.config() == w.DEFAULTS
    w.WAVE_TO_CHAT_FILE.write_text(json.dumps({"enabled": False, "cooldown_s": -3,
                                               "min_waves": 50}))
    assert w.config() == w.WaveConfig(False, w.DEFAULT_COOLDOWN_S, w.DEFAULT_MIN_WAVES)
