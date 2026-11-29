"""Archive verification: non-destructive, refuses copy claims, never overwrites.

Usage:
  python -m scripts.archive_verify <archive_path> [--dry-run]

Checks:
  - Archive must not contain copy-claim metadata (e.g. "COPY_TO:", "OVERWRITE:")
  - No file within the archive may overwrite an existing file on disk
  - Dry-run by default; --go performs verification-only checks (no extraction)
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
import tarfile
import zipfile


def _basename(name: str) -> str:
    """Get the basename from a path, handling both POSIX and Windows separators."""
    return name.split("/")[-1].split("\\")[-1]


def check_no_overwrite(extract_to: Path, members) -> list[str]:
    """Return list of members that would overwrite existing files."""
    conflicts = []
    for m in members:
        if hasattr(m, "filename"):
            name = m.filename  # ZipInfo
        else:
            name = m.name  # TarInfo
        target = extract_to / name
        if target.exists() and target.is_file():
            conflicts.append(name)
    return conflicts


def verify_tar_archive(archive_path: Path, extract_to: Path, dry_run: bool = True) -> dict:
    """Verify a .tar or .tar.gz archive."""
    results = {"archive": str(archive_path), "conflicts": [], "has_claims": False}
    try:
        with tarfile.open(archive_path, "r:*") as tf:
            members = tf.getmembers()
            for m in members:
                base = _basename(m.name)
                if base.startswith("COPY_TO_") or base.startswith("OVERWRITE_"):
                    results["has_claims"] = True
                    results["conflicts"].append(f"copy claim in archive member: {m.name}")
                if hasattr(m, "pax_headers") and m.pax_headers:
                    for k, v in m.pax_headers.items():
                        if "copy" in k.lower() or "overwrite" in k.lower():
                            results["has_claims"] = True
                            results["conflicts"].append(f"copy claim in pax header: {k}={v}")
            if not dry_run:
                conflicts = check_no_overwrite(extract_to, members)
                if conflicts:
                    results["conflicts"].extend(conflicts)
            else:
                conflicts = check_no_overwrite(extract_to, members)
                if conflicts:
                    results["conflicts"].extend(
                        [f"(dry-run) would conflict: {c}" for c in conflicts]
                    )
    except Exception as e:
        results["error"] = str(e)
    return results


def verify_zip_archive(archive_path: Path, extract_to: Path, dry_run: bool = True) -> dict:
    """Verify a .zip archive."""
    results = {"archive": str(archive_path), "conflicts": [], "has_claims": False}
    try:
        with zipfile.ZipFile(archive_path, "r") as zf:
            for info in zf.infolist():
                base = _basename(info.filename)
                if base.startswith("COPY_TO_") or base.startswith("OVERWRITE_"):
                    results["has_claims"] = True
                    results["conflicts"].append(f"copy claim in archive member: {info.filename}")
            if not dry_run:
                conflicts = check_no_overwrite(extract_to, zf.infolist())
                if conflicts:
                    results["conflicts"].extend(conflicts)
            else:
                conflicts = check_no_overwrite(extract_to, zf.infolist())
                if conflicts:
                    results["conflicts"].extend(
                        [f"(dry-run) would conflict: {c}" for c in conflicts]
                    )
    except Exception as e:
        results["error"] = str(e)
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Archive verification (non-destructive)")
    parser.add_argument("archive", help="Path to archive (.tar, .tar.gz, .zip)")
    parser.add_argument(
        "--dry-run", action="store_true", default=True,
        help="Check without extracting (default)"
    )
    parser.add_argument(
        "--go", action="store_false", dest="dry_run",
        help="Perform verification checks (extraction not performed)"
    )
    parser.add_argument(
        "--extract-to", default="/tmp/archive_verify_dest",
        help="Directory to check for conflicts against"
    )
    args = parser.parse_args(argv)

    archive_path = Path(args.archive)
    if not archive_path.exists():
        print(f"Error: archive not found: {archive_path}", file=sys.stderr)
        return 1

    extract_to = Path(args.extract_to)
    extract_to.mkdir(parents=True, exist_ok=True)

    results = {}
    suffix = archive_path.suffix.lower()
    if suffix in (".tar", ".gz"):
        results = verify_tar_archive(archive_path, extract_to, args.dry_run)
    elif suffix == ".zip":
        results = verify_zip_archive(archive_path, extract_to, args.dry_run)
    else:
        print(f"Unsupported archive format: {suffix}", file=sys.stderr)
        return 1

    if results.get("has_claims"):
        print(f"FAIL: Archive contains copy-claim metadata: {results['conflicts']}")
        return 1

    if results.get("conflicts"):
        print(f"FAIL: Archive would overwrite existing files: {results['conflicts']}")
        return 1

    if results.get("error"):
        print(f"ERROR: {results['error']}", file=sys.stderr)
        return 1

    print(f"PASS: Archive verification OK — no copy claims, no overwrite conflicts")
    return 0


if __name__ == "__main__":
    sys.exit(main())