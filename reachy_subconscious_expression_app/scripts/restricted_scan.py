#!/usr/bin/env python3
"""Restricted-artifact classifier for issue #239 (read-only, offline).

Given a manifest of candidate paths (the four recovery archives and the
original non-Git Pipecat terse directory) or a directory to walk, flag any
artifact that must NEVER be uploaded to a source repository: environment
files, credentials, logs/transcripts, source backups, audio, images, model
weights. Exit 1 (fail closed) if any restricted artifact is present, 0 if the
set is clean. It never writes, uploads or opens file contents — only names.

Usage:
    python3 -m reachy_subconscious_expression_app.scripts.restricted_scan --manifest PATH
    python3 -m reachy_subconscious_expression_app.scripts.restricted_scan --scan DIR
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

# name glob -> category. Checked case-insensitively against the basename and
# the full path. Order does not matter; the first matching category is reported.
_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("credentials", ("*credential*", "*secret*", "*.pem", "*.key", "*.p12", "*token*")),
    ("env", (".env", "*.env", "*.env.*", "*env.example*")),
    ("logs", ("*.log", "*.jsonl", "*transcript*")),
    ("source_backup", ("*.bundle", "*dirty-files*", "*all-refs*")),
    ("weights", ("*.pt", "*.onnx", "*.tflite", "*.safetensors", "*.ckpt", "*.h5")),
    ("audio", ("*.wav", "*.mp3", "*.flac", "*.m4a", "*.ogg", "*.opus")),
    ("images", ("*.jpg", "*.jpeg", "*.png", "*.gif", "*.bmp", "*.heic", "*.webp")),
)


def classify(path: str) -> str | None:
    """Return the restricted category for a path, or None if clean."""
    lower = path.lower()
    base = os.path.basename(lower)
    for category, globs in _RULES:
        for glob in globs:
            if _glob_match(glob, base) or _glob_match(glob, lower):
                return category
    return None


def _glob_match(pattern: str, value: str) -> bool:
    import fnmatch

    return fnmatch.fnmatch(value, pattern)


def _paths_from_manifest(manifest_path: Path) -> list[str]:
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    if isinstance(data, list):
        return [str(p) for p in data]
    if isinstance(data, dict):
        if isinstance(data.get("paths"), list):
            return [str(p) for p in data["paths"]]
        if isinstance(data.get("archives"), list):
            return [str(a.get("path", "")) for a in data["archives"]]
    raise ValueError("manifest must be a list, or contain paths/archives")


def _scan_dir(root: Path) -> list[str]:
    found: list[str] = []
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            found.append(os.path.join(dirpath, name))
    return found


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Restricted-artifact classifier (#239).")
    ap.add_argument("--manifest", type=Path, help="JSON manifest of candidate paths")
    ap.add_argument("--scan", type=Path, help="Directory to walk read-only")
    args = ap.parse_args(argv)

    if args.manifest is None and args.scan is None:
        print("error: --manifest or --scan is required", file=sys.stderr)
        return 2
    try:
        paths = _paths_from_manifest(args.manifest) if args.manifest else _scan_dir(args.scan)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    findings: list[tuple[str, str]] = []
    for p in paths:
        category = classify(p)
        if category:
            findings.append((category, p))

    if findings:
        print("FAIL: restricted artifacts present — do NOT upload to a source repo:")
        for category, p in findings:
            print(f"  {category}: {p}")
        return 1
    print(f"PASS: {len(paths)} path(s) clean — no restricted artifacts detected")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())