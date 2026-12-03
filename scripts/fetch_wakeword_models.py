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
import os
import shutil
import sys
from pathlib import Path

_PKG_MODELS = (
    Path(__file__).resolve().parents[1]
    / "reachy_subconscious_expression_app"
    / "wakewords"
    / "models"
)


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


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Copy wake-word models (#296).")
    ap.add_argument("--src", type=Path, default=None)
    ap.add_argument("--dest", type=Path, default=_PKG_MODELS)
    args = ap.parse_args(argv)

    src = args.src or _default_src()
    if src is None or not src.exists():
        print(
            "error: no model source found (set REACHY_WAKEWORD_MODELS_SRC "
            "or --src, or place models in ~/reachy-boot)",
            file=sys.stderr,
        )
        return 2

    dest = args.dest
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