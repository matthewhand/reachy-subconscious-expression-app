#!/usr/bin/env python3
"""Verify source archive checksums for #239 without copying or modifying archives."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


@dataclass
class ArchiveEntry:
    name: str
    path: Path
    expected_sha256: str
    size_bytes: int = 0
    actual_sha256: str = ""
    verified: bool = False

    def compute_sha256(self) -> str:
        digest = hashlib.sha256()
        with self.path.open("rb") as source:
            for chunk in iter(lambda: source.read(128 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def verify(self) -> tuple[bool, str]:
        actual = self.compute_sha256()
        return actual == self.expected_sha256, actual


@dataclass
class PreservationReport:
    archives: list[ArchiveEntry] = field(default_factory=list)
    destination: str = ""
    dry_run: bool = True
    ok: bool = True
    errors: list[str] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "destination": self.destination,
            "ok": self.ok,
            "errors": self.errors,
            "archives": [
                {
                    "name": a.name,
                    "source": str(a.path),
                    "size_bytes": a.size_bytes,
                    "expected_sha256": a.expected_sha256,
                    "actual_sha256": a.actual_sha256,
                    "verified": a.verified,
                }
                for a in self.archives
            ],
        }


def load_manifest(manifest_path: Path) -> list[ArchiveEntry]:
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("archives"), list) or not data["archives"]:
        raise ValueError("manifest must contain a non-empty archives list")
    entries: list[ArchiveEntry] = []
    seen: set[str] = set()
    for raw in data["archives"]:
        name = raw.get("name")
        raw_path = raw.get("path")
        expected = raw.get("expected_sha256")
        if not isinstance(name, str) or not name:
            raise ValueError("each archive needs a non-empty name")
        if name in seen:
            raise ValueError(f"duplicate archive name: {name}")
        seen.add(name)
        if not isinstance(raw_path, str) or not raw_path:
            raise ValueError(f"{name}: path must be a non-empty string")
        path = Path(raw_path)
        if not path.is_absolute():
            raise ValueError(f"{name}: path must be absolute: {raw_path}")
        if not isinstance(expected, str) or not _SHA256_RE.match(expected):
            raise ValueError(f"{name}: expected_sha256 must be 64 hex chars: {expected!r}")
        entries.append(
            ArchiveEntry(name=name, path=path, expected_sha256=expected.lower())
        )
    return entries


def run_preservation(
    manifest: list[ArchiveEntry],
    destination: str,
    dry_run: bool,
    report_path: Path | None = None,
) -> PreservationReport:
    """Verify source checksums; a destination is only a report label."""
    if not dry_run:
        raise ValueError("copy is not supported; this tool verifies source archives only")
    if not manifest:
        raise ValueError("manifest must contain at least one archive")

    report = PreservationReport(destination=destination)
    for source in manifest:
        entry = replace(source, size_bytes=0, actual_sha256="", verified=False)
        report.archives.append(entry)
        try:
            if entry.path.is_symlink():
                raise OSError(f"refusing symlinked source: {entry.path}")
            if not entry.path.is_file():
                raise OSError(f"missing or not a regular file: {entry.path}")
            entry.size_bytes = entry.path.stat().st_size
            entry.verified, entry.actual_sha256 = entry.verify()
            if not entry.verified:
                report.errors.append(f"checksum mismatch for {entry.name}")
        except OSError as exc:
            report.errors.append(f"{entry.name}: {exc}")
    report.ok = not report.errors
    if report_path is not None:
        fd = os.open(report_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(report.to_json(), output, indent=2)
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--manifest", type=Path, help="JSON manifest of source paths and SHA-256 checksums")
    ap.add_argument("--dest", default=os.getenv("OFFHOST_DEST", ""), help="Optional report label only")
    ap.add_argument("--execute", action="store_true", help="Unsupported; exits without copying")
    ap.add_argument("--report", type=Path, help="Write a private JSON report to a new file")
    ap.add_argument("--verify-only", action="store_true", help="Verify source checksums (default)")
    args = ap.parse_args(argv)

    if args.execute:
        log.error("copy is not supported; this tool verifies source archives only")
        return 2
    if args.manifest is None:
        log.error("--manifest is required")
        return 2
    try:
        manifest = load_manifest(args.manifest)
        report = run_preservation(manifest, args.dest, dry_run=True, report_path=args.report)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        log.error("Source verification could not complete: %s", exc)
        return 2
    for error in report.errors:
        log.error("%s", error)
    if report.ok:
        log.info("Source checksums verified; nothing was copied or restored")
    return 0 if report.ok else 1


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    sys.exit(main())
