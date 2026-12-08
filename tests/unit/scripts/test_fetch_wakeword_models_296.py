"""#296 — wake-word models are packaged and fetchable for a fresh install."""

from __future__ import annotations

import json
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


def _pair(source: Path, name: str) -> None:
    (source / f"{name}.json").write_text(json.dumps({
        "type": "micro", "model": f"{name}.tflite",
    }))
    # Only the container header is under test here. The installed verifier
    # exercises the detector runtime with the release assets.
    (source / f"{name}.tflite").write_bytes(b"\0\0\0\0TFL3fixture")


def _release(source: Path, dest: Path):
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--release", "--src", str(source),
         "--dest", str(dest)], capture_output=True, text=True,
    )


def test_release_rejects_incomplete_input_without_writing(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _pair(src, "okay_nabu")
    dest = tmp_path / "build" / "models"
    result = _release(src, dest)
    assert result.returncode == 2
    assert "missing required wake-word pair: stop" in result.stderr
    assert not dest.exists()


def test_release_rejects_manifest_escape_and_truncated_weights(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _pair(src, "okay_nabu")
    _pair(src, "stop")
    config, weights = src / "stop.json", src / "stop.tflite"
    config.write_text(json.dumps({"type": "micro", "model": "../stop.tflite"}))
    dest = tmp_path / "models"
    result = _release(src, dest)
    assert result.returncode == 2 and "adjacent" in result.stderr
    assert not dest.exists()

    _pair(src, "stop")
    weights.write_bytes(b"TFL3")
    result = _release(src, dest)
    assert result.returncode == 2 and "TensorFlow Lite" in result.stderr
    assert not dest.exists()


def test_release_copies_only_complete_pairs_without_clobbering(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _pair(src, "okay_nabu")
    _pair(src, "stop")
    (src / "unrelated.json").write_text("{}")
    (src / "orphan.tflite").write_bytes(b"irrelevant")
    dest = tmp_path / "build" / "models"

    result = _release(src, dest)
    assert result.returncode == 0, result.stderr
    assert {p.name for p in dest.iterdir()} == {
        "okay_nabu.json", "okay_nabu.tflite", "stop.json", "stop.tflite",
    }
    previous = (dest / "stop.tflite").read_bytes()
    (src / "stop.tflite").write_bytes(b"\0\0\0\0TFL3replacement")
    result = _release(src, dest)
    assert result.returncode == 2 and "already exists" in result.stderr
    assert (dest / "stop.tflite").read_bytes() == previous


def test_release_does_not_follow_symlink_to_model(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _pair(src, "okay_nabu")
    _pair(src, "stop")
    stop = src / "stop.tflite"
    original = tmp_path / stop.name
    stop.rename(original)
    stop.symlink_to(original)

    dest = tmp_path / "models"
    result = _release(src, dest)
    assert result.returncode == 2 and "symlinks" in result.stderr
    assert not dest.exists()


def test_release_rejects_duplicate_model_names_across_libraries(tmp_path):
    src = tmp_path / "src"
    nested = src / "openWakeWord"
    nested.mkdir(parents=True)
    _pair(src, "okay_nabu")
    _pair(src, "stop")
    _pair(nested, "okay_nabu")
    dest = tmp_path / "models"
    result = _release(src, dest)
    assert result.returncode == 2 and "duplicate detector name" in result.stderr
    assert not dest.exists()
