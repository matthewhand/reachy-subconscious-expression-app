#!/usr/bin/env python3
"""Copy wake-word models into the package for a fresh install (#296).

A pip-installed wheel has zero ``wakewords/models`` because ``*.tflite`` is
gitignored and the models are populated out-of-band. This script copies the
model files from a local source directory (default ``~/reachy-boot`` or
``$REACHY_WAKEWORD_MODELS_SRC``) into the package's ``wakewords/models`` so a
fresh daemon install loads detectors. It never downloads (no network/spend).

Usage:
    python3 scripts/fetch_wakeword_models.py [--src DIR] [--dest DIR]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

_PKG_MODELS = (
    Path(__file__).resolve().parents[1]
    / "reachy_subconscious_expression_app"
    / "wakewords"
    / "models"
)
_REQUIRED = ("okay_nabu", "stop")
_MICRO_TYPES = {"micro", "microWakeWord"}
_OPEN_TYPES = {"open", "openWakeWord"}


def _default_src() -> Path | None:
    env = os.environ.get("REACHY_WAKEWORD_MODELS_SRC")
    if env:
        return Path(env)
    home = Path.home() / "reachy-boot" / "wakewords" / "models"
    if home.exists():
        return home
    home2 = Path.home() / "reachy-boot" / "models"
    if home2.exists():
        return home2
    return None


def _check_pair(manifest: Path, weights: Path, *, required: bool) -> None:
    if manifest.is_symlink() or weights.is_symlink():
        raise ValueError(f"{manifest.name}: release files must not be symlinks")
    config = json.loads(manifest.read_text(encoding="utf-8"))
    if not isinstance(config, dict):
        raise ValueError(f"{manifest.name}: expected a model manifest")
    kind = config.get("type")
    types = _MICRO_TYPES if required else _MICRO_TYPES | _OPEN_TYPES
    if not isinstance(kind, str) or kind not in types:
        raise ValueError(f"{manifest.name}: unsupported detector type")
    if kind in _MICRO_TYPES and config.get("model") != weights.name:
        raise ValueError(f"{manifest.name}: model must name its adjacent weights")
    with weights.open("rb") as stream:
        if stream.read(8)[4:] != b"TFL3":
            raise ValueError(f"{weights.name}: missing TensorFlow Lite file identifier")


def _stage_release(src: Path, dest: Path) -> int:
    """Stage model pairs using the same layout as the runtime registry."""
    if dest.exists() or dest.is_symlink():
        raise ValueError("release destination already exists; use a fresh build tree")
    for name in _REQUIRED:
        if not (src / f"{name}.json").is_file() or not (src / f"{name}.tflite").is_file():
            raise ValueError(f"missing required wake-word pair: {name}")

    files = []
    names = set()
    for directory in (src, src / "openWakeWord"):
        if directory.is_symlink() and directory != src:
            raise ValueError("openWakeWord release directory must not be a symlink")
        for manifest in sorted(directory.glob("*.json")):
            weights = manifest.with_suffix(".tflite")
            if not weights.is_file():
                continue
            if manifest.stem in names:
                raise ValueError(f"duplicate detector name: {manifest.stem}")
            required = directory == src and manifest.stem in _REQUIRED
            _check_pair(manifest, weights, required=required)
            names.add(manifest.stem)
            files.extend((manifest, weights))

    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".wake-models-") as stage_dir:
        stage = Path(stage_dir) / dest.name
        stage.mkdir()
        for source in files:
            target = stage / source.relative_to(src)
            target.parent.mkdir(exist_ok=True)
            shutil.copy2(source, target)
        stage.rename(dest)
    return len(files)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Copy wake-word models (#296).")
    ap.add_argument("--src", type=Path, default=None)
    ap.add_argument("--dest", type=Path, default=_PKG_MODELS)
    ap.add_argument("--release", action="store_true",
                    help="stage validated detector pairs into a fresh build tree")
    args = ap.parse_args(argv)

    src = args.src or _default_src()
    if src is None or not src.is_dir():
        print(
            "error: no model source found (set REACHY_WAKEWORD_MODELS_SRC "
            "or --src, or place models in ~/reachy-boot)",
            file=sys.stderr,
        )
        return 2

    dest = args.dest
    if args.release:
        try:
            copied = _stage_release(src, dest)
        except (OSError, ValueError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        print(f"staged {copied // 2} wake-word model pair(s)")
        return 0

    dest.mkdir(parents=True, exist_ok=True)
    copied = 0
    for f in src.rglob("*"):
        if f.suffix.lower() in (".tflite", ".json"):
            rel = f.relative_to(src)
            out = dest / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, out)
            copied += 1
    print(f"copied {copied} model file(s) from {src} to {dest}")
    return 0 if copied else 1


if __name__ == "__main__":
    raise SystemExit(main())
