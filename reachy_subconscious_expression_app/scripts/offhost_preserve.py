#!/usr/bin/env python3
"""Off-host preservation script for #239.

Dry-run capable, configurable destination via OFFHOST_DEST env var,
no credentials in repo, no upload operation now.

Four private recovery archives on Ubuntu-Max are preserved. Originals
remain untouched; checksums are verified against manifest; a report is
emitted to stdout and (optionally) written to a JSON file.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger("offhost_preserve")


def _configure_logging() -> None:
    """Configure logging only when script is invoked directly."""
    if not logging.getLogger("offhost_preserve").handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
        log.addHandler(handler)
        log.setLevel(logging.INFO)


_configure_logging()


@dataclass
class ArchiveEntry:
    """One archive file with its expected checksum."""

    name: str
    path: Path
    expected_sha256: str
    size_bytes: int = 0

    def compute_sha256(self) -> str:
        h = hashlib.sha256()
        with self.path.open("rb") as f:
            for chunk in iter(lambda: f.read(128 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()

    def verify(self) -> tuple[bool, str]:
        """Return (ok, actual_sha256)."""
        actual = self.compute_sha256()
        return actual == self.expected_sha256, actual


@dataclass
class PreservationReport:
    """Report produced by a dry-run or real preservation run."""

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
                    "actual_sha256": a.compute_sha256() if a.path.exists() else "",
                    "verified": a.verify()[0],
                }
                for a in self.archives
            ],
        }


# ---------------------------------------------------------------------------
# Known archives (names and expected checksums must be filled by owner).
# These are the four private recovery archives on Ubuntu-Max.
# ---------------------------------------------------------------------------

DEFAULT_MANIFEST: list[ArchiveEntry] = [
    ArchiveEntry(
        name="pipecat-terse-env",
        path=Path("/home/matthewh/private-archives/pipecat-terse-env.tar.gz.enc"),
        expected_sha256="OWNER_MUST_FILL",
    ),
    ArchiveEntry(
        name="pipecat-terse-logs",
        path=Path("/home/matthewh/private-archives/pipecat-terse-logs.tar.gz.enc"),
        expected_sha256="OWNER_MUST_FILL",
    ),
    ArchiveEntry(
        name="pipecat-terse-source-backup-1",
        path=Path("/home/matthewh/private-archives/pipecat-terse-source-backup-1.tar.gz.enc"),
        expected_sha256="OWNER_MUST_FILL",
    ),
    ArchiveEntry(
        name="pipecat-terse-source-backup-2",
        path=Path("/home/matthewh/private-archives/pipecat-terse-source-backup-2.tar.gz.enc"),
        expected_sha256="OWNER_MUST_FILL",
    ),
]


def load_manifest(manifest_path: Path | None) -> list[ArchiveEntry]:
    """Load archive manifest from JSON file or use built-in defaults."""
    if manifest_path and manifest_path.exists():
        data = json.loads(manifest_path.read_text())
        return [
            ArchiveEntry(
                name=e["name"],
                path=Path(e["path"]),
                expected_sha256=e["expected_sha256"],
                size_bytes=e.get("size_bytes", 0),
            )
            for e in data.get("archives", [])
        ]
    return DEFAULT_MANIFEST


def run_preservation(
    manifest: list[ArchiveEntry],
    destination: str,
    dry_run: bool,
    report_path: Path | None = None,
) -> PreservationReport:
    """Verify checksums and (if not dry-run) copy to destination.

    The destination is an opaque string (path, s3://, gs://, etc.). This
    script does not implement upload; the owner provides the actual copy
    command or pipeline. We only validate checksums and produce a report.
    """
    report = PreservationReport(
        archives=manifest, destination=destination, dry_run=dry_run
    )

    for entry in manifest:
        if not entry.path.exists():
            msg = f"missing: {entry.path}"
            log.error(msg)
            report.ok = False
            report.errors.append(msg)
            continue

        entry.size_bytes = entry.path.stat().st_size
        ok, actual = entry.verify()
        if not ok:
            msg = (
                f"checksum mismatch for {entry.name}: "
                f"expected {entry.expected_sha256[:16]}..., got {actual[:16]}..."
            )
            log.error(msg)
            report.ok = False
            report.errors.append(msg)
        else:
            log.info(
                "%s: OK (%d bytes, sha256=%s...)",
                entry.name,
                entry.size_bytes,
                actual[:16],
            )

        if not dry_run:
            # In real mode the owner would invoke their chosen copy tool here.
            # We emit a log line the owner can hook.
            log.info("COPY %s -> %s/%s", entry.path, destination, entry.name)

    if report_path:
        report_path.write_text(json.dumps(report.to_json(), indent=2))
        log.info("Report written to %s", report_path)

    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Off-host preservation for #239 (dry-run by default)"
    )
    ap.add_argument(
        "--manifest",
        type=Path,
        help="JSON manifest with archive paths and expected SHA-256 checksums",
    )
    ap.add_argument(
        "--dest",
        dest="destination",
        default=os.environ.get("OFFHOST_DEST", ""),
        help="Destination (path, s3://, gs://, etc.). Default: $OFFHOST_DEST",
    )
    ap.add_argument(
        "--execute",
        action="store_true",
        help="Actually copy (default is dry-run). Requires --dest.",
    )
    ap.add_argument(
        "--report",
        type=Path,
        help="Write JSON report to this file",
    )
    ap.add_argument(
        "--verify-only",
        action="store_true",
        help="Only verify checksums; do not copy even with --execute",
    )
    args = ap.parse_args(argv)

    if args.execute and not args.destination:
        log.error("--execute requires --dest or $OFFHOST_DEST")
        return 2

    if not args.destination and not args.verify_only:
        log.warning("No destination set (dry-run only); set --dest or $OFFHOST_DEST")

    manifest = load_manifest(args.manifest)
    dry_run = not args.execute or args.verify_only

    report = run_preservation(manifest, args.destination, dry_run, args.report)

    if report.ok:
        log.info("Preservation %s: all archives verified", "dry-run" if dry_run else "execute")
        return 0
    else:
        log.error("Preservation %s failed: %d error(s)", "dry-run" if dry_run else "execute", len(report.errors))
        return 1


if __name__ == "__main__":
    sys.exit(main())