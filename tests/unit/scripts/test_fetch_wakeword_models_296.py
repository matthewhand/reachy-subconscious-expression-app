"""#296 — wake-word models are packaged and fetchable for a fresh install."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
PYPROJECT = REPO / "pyproject.toml"
SCRIPT = REPO / "scripts" / "fetch_wakeword_models.py"


def test_package_data_includes_models():
    txt = PYPROJECT.read_text()
    assert "wakewords/models/*.tflite" in txt
    assert "wakewords/models/*.json" in txt


def test_fetch_script_copies_models(tmp_path):
    src = tmp_path / "src"
    (src / "openWakeWord").mkdir(parents=True)
    (src / "okay_nabu.tflite").write_bytes(b"x")
    (src / "okay_nabu.json").write_text("{}")
    (src / "openWakeWord" / "hey.tflite").write_bytes(b"y")
    dest = tmp_path / "dest"
    r = subprocess.run(
        [sys.executable, str(SCRIPT), "--src", str(src), "--dest", str(dest)],
        capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert (dest / "okay_nabu.tflite").is_file()
    assert (dest / "openWakeWord" / "hey.tflite").is_file()


def test_fetch_script_errors_without_source(tmp_path):
    r = subprocess.run(
        [sys.executable, str(SCRIPT), "--src", str(tmp_path / "nope"),
         "--dest", str(tmp_path / "d")],
        capture_output=True, text=True)
    assert r.returncode == 2