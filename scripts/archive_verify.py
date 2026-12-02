"""Archive verification: read-only; refuses copy claims and unsafe members.

Usage:
  python scripts/archive_verify.py <archive_path> [--dry-run | --go] [--extract-to DIR]

The verifier never extracts, copies or writes anything. The archive is opened
read-only; the only filesystem access besides the archive itself is stat()
against --extract-to to detect existing-file conflicts — the target directory
is never created.

Dry-run (default) performs metadata checks plus targeted reads of symlink
members (to resolve link targets). --go additionally reads every zip member to
verify CRCs. Both modes are read-only; both exit 1 on any finding and 0 when
clean. Tar header checksums are enforced by tarfile while listing, so they run
in both modes.

Checks (any hit fails the run):
  copy-claim     member path components, or tar pax-header keys/values, that
                 look like copy directives (COPY_TO / OVERWRITE followed by
                 ':' or '_', case-insensitive)
  unsafe member  absolute paths or any '..' path component
  unsafe link    symlink/hardlink members whose target escapes the archive
                 (absolute target or a '..' component)
  overwrite      a non-directory member whose target under --extract-to
                 already exists (file, symlink — including broken ones — or
                 directory)
  corrupt        unreadable or malformed container; zip CRC mismatch (--go)

Format is sniffed with tarfile.is_tarfile / zipfile.is_zipfile, so .tgz,
.tar.bz2, .tar.xz and extension-less archives are all supported.
"""
from __future__ import annotations

import argparse
import re
import stat
import sys
import tarfile
import zipfile
import zlib
from pathlib import Path
from typing import TypeAlias

ArchiveMember: TypeAlias = tarfile.TarInfo | zipfile.ZipInfo
_CLAIM_NAME_RE = re.compile(r"^(COPY_TO|OVERWRITE)[_:]", re.IGNORECASE)
_CLAIM_KEY_RE = re.compile(r"^(COPY_TO|OVERWRITE)(?:[:_]|$)", re.IGNORECASE)
_CLAIM_VALUE_RE = re.compile(r"(COPY_TO|OVERWRITE)[:_]", re.IGNORECASE)
_MAX_LINK_BYTES = 4096
_ZIP_READ_ERRORS = (zipfile.BadZipFile, EOFError, OSError, RuntimeError, zlib.error)


class _StrictTarInfo(tarfile.TarInfo):
    @classmethod
    def fromtarfile(cls, archive: tarfile.TarFile) -> tarfile.TarInfo:
        # TarFile.next otherwise treats several bad headers after the first as EOF.
        try:
            return super().fromtarfile(archive)
        except (tarfile.InvalidHeaderError, tarfile.TruncatedHeaderError) as exc:
            raise tarfile.ReadError(str(exc)) from exc


def _member_name(member: object) -> str:
    """Member filename for both tarfile.TarInfo and zipfile.ZipInfo."""
    name = getattr(member, "filename", None)
    if name is None:
        name = getattr(member, "name", "")
    return str(name)


def _path_parts(name: str) -> list[str]:
    return name.replace("\\", "/").split("/")


def _is_unsafe_path(name: str) -> bool:
    """True for absolute paths, drive letters, or any '..' component."""
    if name.startswith(("/", "\\")) or (len(name) >= 2 and name[1] == ":"):
        return True
    return ".." in _path_parts(name)


def _claim_hits_in_name(name: str) -> bool:
    """True when any path component looks like a copy directive."""
    return any(_CLAIM_NAME_RE.match(part) for part in _path_parts(name))


def _member_is_dir(member: object) -> bool:
    isdir = getattr(member, "isdir", None)  # TarInfo
    if callable(isdir):
        return bool(isdir())
    is_dir = getattr(member, "is_dir", None)  # ZipInfo
    if callable(is_dir):
        return bool(is_dir())
    return False


def _claim_findings(members: list[ArchiveMember]) -> list[str]:
    """Copy-claim hits in member names and tar pax headers."""
    findings: list[str] = []
    for m in members:
        name = _member_name(m)
        if _claim_hits_in_name(name):
            findings.append(f"copy-claim in member name: {name}")
        pax = getattr(m, "pax_headers", None) or {}
        for key, value in pax.items():
            if _CLAIM_KEY_RE.match(str(key)) or _CLAIM_VALUE_RE.search(str(value)):
                findings.append(f"copy-claim in pax header: {key}={value}")
    return findings


def _duplicate_findings(members: list[ArchiveMember]) -> list[str]:
    """Member names that appear more than once (can shadow on extraction)."""
    seen: set[str] = set()
    dupes: set[str] = set()
    for m in members:
        name = _member_name(m)
        if name in seen:
            dupes.add(name)
        else:
            seen.add(name)
    return [f"duplicate member name: {name}" for name in sorted(dupes)]


def _tar_unsafe_findings(members: list[ArchiveMember]) -> list[str]:
    """Unsafe names and escaping tar link targets."""
    findings: list[str] = []
    for m in members:
        name = m.name
        if _is_unsafe_path(name):
            findings.append(f"unsafe member name: {name}")
            continue
        if m.issym() or m.islnk():
            target = m.linkname or ""
            if _is_unsafe_path(target):
                kind = "symlink" if m.issym() else "hardlink"
                findings.append(f"unsafe {kind} target: {name} -> {target}")
    return findings


def _zip_is_symlink(info: zipfile.ZipInfo) -> bool:
    return (info.external_attr >> 16) & 0o170000 == 0o120000  # S_IFLNK


def check_no_overwrite(extract_to: Path, members: list[ArchiveMember]) -> list[str]:
    """Members whose target under ``extract_to`` already exists.

    Existing real directories are allowed for directory members. Reject
    symlinked or non-directory parents without following them.
    """
    conflicts: list[str] = []
    for m in members:
        name = _member_name(m)
        if _is_unsafe_path(name):
            continue  # already reported as unsafe; do not stat outside the tree
        parts = [*extract_to.parts, *(p for p in _path_parts(name) if p not in ("", "."))]
        current = Path()
        for index, part in enumerate(parts):
            current /= part
            try:
                mode = current.lstat().st_mode
            except FileNotFoundError:
                break
            except OSError as exc:
                conflicts.append(f"{name}: cannot inspect destination ({exc.strerror})")
                break
            last = index == len(parts) - 1
            if (not last or _member_is_dir(m)) and not stat.S_ISDIR(mode):
                conflicts.append(f"{name}: destination component is not a real directory: {current}")
                break
            if last and not _member_is_dir(m):
                conflicts.append(name)
    return conflicts


def verify_tar_archive(archive_path: Path, extract_to: Path, dry_run: bool = True) -> dict:
    """Read-only verification of a tar archive (plain, gz, bz2, xz)."""
    results: dict = {
        "archive": str(archive_path),
        "claims": [],
        "unsafe": [],
        "conflicts": [],
        "corrupt": None,
    }
    try:
        with tarfile.open(archive_path, "r:*", tarinfo=_StrictTarInfo) as tf:
            members = tf.getmembers()
    except (tarfile.TarError, EOFError, OSError, zlib.error) as e:
        results["corrupt"] = f"unreadable tar: {e}"
        return results
    results["claims"] = _claim_findings(members)
    results["unsafe"] = _tar_unsafe_findings(members) + _duplicate_findings(members)
    prefix = "(dry-run) " if dry_run else ""
    results["conflicts"] = [f"{prefix}{c}" for c in check_no_overwrite(extract_to, members)]
    return results


def verify_zip_archive(archive_path: Path, extract_to: Path, dry_run: bool = True) -> dict:
    """Read-only verification of a zip archive."""
    results: dict = {
        "archive": str(archive_path),
        "claims": [],
        "unsafe": [],
        "conflicts": [],
        "corrupt": None,
    }
    try:
        zf = zipfile.ZipFile(archive_path, "r")
    except (zipfile.BadZipFile, OSError) as e:
        results["corrupt"] = f"unreadable zip: {e}"
        return results
    with zf:
        infos = zf.infolist()
        results["claims"] = _claim_findings(infos)
        unsafe: list[str] = []
        for info in infos:
            name = info.filename
            if _is_unsafe_path(name):
                unsafe.append(f"unsafe member name: {name}")
                continue
            if _zip_is_symlink(info):
                if info.file_size > _MAX_LINK_BYTES:
                    unsafe.append(f"oversized symlink target: {name}")
                    continue
                try:
                    target = zf.read(info).decode("utf-8", "replace")
                except _ZIP_READ_ERRORS as e:
                    unsafe.append(f"unreadable symlink member {name}: {e}")
                    continue
                if _is_unsafe_path(target):
                    unsafe.append(f"unsafe symlink target: {name} -> {target}")
        results["unsafe"] = unsafe + _duplicate_findings(infos)
        prefix = "(dry-run) " if dry_run else ""
        results["conflicts"] = [f"{prefix}{c}" for c in check_no_overwrite(extract_to, infos)]
        if not dry_run:
            findings = _zip_integrity_findings(zf)
            if findings:
                results["corrupt"] = "; ".join(findings)
    return results


def _zip_integrity_findings(zf: zipfile.ZipFile) -> list[str]:
    """CRC-check every member; returns human-readable findings."""
    for info in zf.infolist():
        try:
            # Opening by name would check the last duplicate every time.
            with zf.open(info) as member:
                while member.read(1024 * 1024):
                    pass
        except _ZIP_READ_ERRORS as exc:
            return [f"unreadable zip member {info.filename}: {exc}"]
    return []


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Archive verification (read-only)")
    parser.add_argument("archive", help="Path to archive (.tar, .tar.gz, .tgz, .zip, ...)")
    parser.add_argument(
        "--dry-run", action="store_true", default=True,
        help="Metadata-only checks; no full data verification (default)",
    )
    parser.add_argument(
        "--go", action="store_false", dest="dry_run",
        help="Full verification: also CRC-checks every zip member (still read-only)",
    )
    parser.add_argument(
        "--extract-to", default="/tmp/archive_verify_dest",
        help="Directory to stat for existing-file conflicts (never created)",
    )
    args = parser.parse_args(argv)

    archive_path = Path(args.archive)
    if not archive_path.exists():
        print(f"Error: archive not found: {archive_path}", file=sys.stderr)
        return 1

    extract_to = Path(args.extract_to)

    try:
        is_tar = tarfile.is_tarfile(archive_path)
        is_zip = zipfile.is_zipfile(archive_path)
    except OSError as e:
        print(f"Error: cannot read archive: {e}", file=sys.stderr)
        return 1

    if is_tar:
        results = verify_tar_archive(archive_path, extract_to, args.dry_run)
    elif is_zip:
        results = verify_zip_archive(archive_path, extract_to, args.dry_run)
    else:
        print(f"Error: unsupported archive format (not tar or zip): {archive_path}", file=sys.stderr)
        return 1

    problems = 0
    if results["claims"]:
        print(f"FAIL: copy-claim in archive: {results['claims']}")
        problems += 1
    if results["unsafe"]:
        print(f"FAIL: unsafe member: {results['unsafe']}")
        problems += 1
    if results["conflicts"]:
        print(f"FAIL: archive would overwrite existing files: {results['conflicts']}")
        problems += 1
    if results["corrupt"]:
        print(f"FAIL: corrupt archive: {results['corrupt']}")
        problems += 1
    if problems:
        return 1

    print("PASS: Archive verification OK — no copy-claim, unsafe, overwrite or integrity findings")
    return 0


if __name__ == "__main__":
    sys.exit(main())
