"""Tests for scripts/archive_verify.py — offline, hermetic, non-destructive.

Covers issue #281 plus verified sweep defects (path traversal, symlink escape,
CRC integrity with --go, pax header claims).
Run:
    python3 -m pytest tests/unit/scripts/test_archive_verify.py -q
"""
from __future__ import annotations

import io
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path
import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts" / "archive_verify.py"


def run_script(*args: str) -> tuple[int, str]:
    """Run archive_verify.py with the given args; return (exit_code, stdout+stderr)."""
    result = subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True, text=True,
    )
    return result.returncode, result.stdout + result.stderr


# ---------------------------------------------------------------------------
# Fixtures: archives are built in-process; the script itself never writes.
# ---------------------------------------------------------------------------


@pytest.fixture
def clean_tar(tmp_path: Path) -> Path:
    a = tmp_path / "clean.tar.gz"
    with tarfile.open(a, "w:gz") as tf:
        ti = tarfile.TarInfo("data.txt")
        ti.size = len(b"content")
        tf.addfile(ti, io.BytesIO(b"content"))
    return a


@pytest.fixture
def clean_zip(tmp_path: Path) -> Path:
    a = tmp_path / "clean.zip"
    with zipfile.ZipFile(a, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr("data.txt", "content")
    return a


# --- copy-claim fixtures ----------------------------------------------------


@pytest.fixture
def claim_tar_basename(tmp_path: Path) -> Path:
    a = tmp_path / "claim.tar.gz"
    with tarfile.open(a, "w:gz") as tf:
        ti = tarfile.TarInfo("COPY_TO_target.txt")
        ti.size = len(b"claimed")
        tf.addfile(ti, io.BytesIO(b"claimed"))
    return a


@pytest.fixture
def claim_tar_pax_key(tmp_path: Path) -> Path:
    """tar in PAX format with pax header COPY_TO as key."""
    a = tmp_path / "claim_pax.tar.gz"
    with tarfile.open(a, "w:gz", format=tarfile.PAX_FORMAT) as tf:
        ti = tarfile.TarInfo("normal.txt")
        ti.size = 1
        ti.pax_headers = {"COPY_TO": "/somewhere"}
        tf.addfile(ti, io.BytesIO(b"x"))
    return a


@pytest.fixture
def claim_tar_pax_value(tmp_path: Path) -> Path:
    """tar in PAX format with pax header comment containing COPY_TO."""
    a = tmp_path / "claim_pval.tar.gz"
    with tarfile.open(a, "w:gz", format=tarfile.PAX_FORMAT) as tf:
        ti = tarfile.TarInfo("normal.txt")
        ti.size = 1
        ti.pax_headers = {"comment": "COPY_TO:/x"}
        tf.addfile(ti, io.BytesIO(b"x"))
    return a


@pytest.fixture
def claim_zip_basename(tmp_path: Path) -> Path:
    a = tmp_path / "claim.zip"
    with zipfile.ZipFile(a, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr("COPY_TO_target.txt", "claimed")
    return a


# --- unsafe path fixtures ---------------------------------------------------


@pytest.fixture
def traversal_tar(tmp_path: Path) -> Path:
    a = tmp_path / "traversal.tar.gz"
    with tarfile.open(a, "w:gz") as tf:
        ti = tarfile.TarInfo("../evil.txt")
        ti.size = len(b"evil")
        tf.addfile(ti, io.BytesIO(b"evil"))
    return a


@pytest.fixture
def absolute_tar(tmp_path: Path) -> Path:
    a = tmp_path / "absolute.tar.gz"
    with tarfile.open(a, "w:gz") as tf:
        ti = tarfile.TarInfo("/etc/evil")
        ti.size = len(b"evil")
        tf.addfile(ti, io.BytesIO(b"evil"))
    return a


@pytest.fixture
def traversal_zip(tmp_path: Path) -> Path:
    a = tmp_path / "traversal.zip"
    with zipfile.ZipFile(a, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr("../evil.txt", "evil")
    return a


@pytest.fixture
def absolute_zip(tmp_path: Path) -> Path:
    a = tmp_path / "absolute.zip"
    with zipfile.ZipFile(a, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr("/etc/evil", "evil")
    return a


# --- unsafe link fixtures ---------------------------------------------------


@pytest.fixture
def escaping_symlink_tar(tmp_path: Path) -> Path:
    a = tmp_path / "escaping_symlink.tar.gz"
    with tarfile.open(a, "w:gz") as tf:
        ti = tarfile.TarInfo("link.txt")
        ti.type = tarfile.SYMTYPE
        ti.linkname = "../../etc/passwd"
        tf.addfile(ti)
    return a


@pytest.fixture
def internal_symlink_tar(tmp_path: Path) -> Path:
    a = tmp_path / "internal_symlink.tar.gz"
    with tarfile.open(a, "w:gz") as tf:
        ti = tarfile.TarInfo("link.txt")
        ti.type = tarfile.SYMTYPE
        ti.linkname = "data.txt"
        tf.addfile(ti)
    return a


@pytest.fixture
def escaping_hardlink_tar(tmp_path: Path) -> Path:
    a = tmp_path / "escaping_hardlink.tar.gz"
    with tarfile.open(a, "w:gz") as tf:
        ti = tarfile.TarInfo("link2.txt")
        ti.type = tarfile.LNKTYPE
        ti.linkname = "../../etc/passwd"
        tf.addfile(ti)
    return a


# --- overwrite conflict fixtures --------------------------------------------


@pytest.fixture
def conflict_tar(tmp_path: Path) -> Path:
    a = tmp_path / "conflict.tar.gz"
    with tarfile.open(a, "w:gz") as tf:
        ti = tarfile.TarInfo("data.txt")
        ti.size = len(b"new")
        tf.addfile(ti, io.BytesIO(b"new"))
    return a


@pytest.fixture
def conflict_dir_on_disk(tmp_path: Path) -> Path:
    """Tar where extract target already has data.txt as a directory."""
    a = tmp_path / "conflict_dir.tar.gz"
    with tarfile.open(a, "w:gz") as tf:
        ti = tarfile.TarInfo("data.txt")
        ti.size = len(b"new")
        tf.addfile(ti, io.BytesIO(b"new"))
    dest = tmp_path / "dest_dir"
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "data.txt").mkdir(parents=True, exist_ok=True)
    return a


@pytest.fixture
def conflict_broken_symlink(tmp_path: Path) -> Path:
    """Tar where extract target is a broken symlink."""
    a = tmp_path / "conflict_link.tar.gz"
    with tarfile.open(a, "w:gz") as tf:
        ti = tarfile.TarInfo("data.txt")
        ti.size = len(b"new")
        tf.addfile(ti, io.BytesIO(b"new"))
    return a


# --- integrity / corrupt fixtures ------------------------------------------


@pytest.fixture
def corrupt_zip(tmp_path: Path) -> Path:
    """Valid zip with one member whose stored data has a flipped byte → CRC mismatch."""
    a = tmp_path / "corrupt.zip"
    with zipfile.ZipFile(a, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr("data.txt", "clean content")
    data = bytearray(a.read_bytes())
    idx = data.find(b"clean content")
    assert idx != -1
    data[idx] ^= 0xFF  # corrupt one byte
    a.write_bytes(bytes(data))
    return a


@pytest.fixture
def empty_tar(tmp_path: Path) -> Path:
    a = tmp_path / "empty.tar.gz"
    with tarfile.open(a, "w:gz") as _tf:
        pass
    return a


@pytest.fixture
def empty_zip(tmp_path: Path) -> Path:
    a = tmp_path / "empty.zip"
    with zipfile.ZipFile(a, "w", zipfile.ZIP_STORED) as _zf:
        pass
    return a


# ---------------------------------------------------------------------------
# Happy-path + baseline checks
# ---------------------------------------------------------------------------


def test_clean_tar_passes(clean_tar: Path, tmp_path: Path):
    code, out = run_script(str(clean_tar), "--extract-to", str(tmp_path / "empty"))
    assert code == 0, out
    assert "PASS" in out


def test_clean_zip_passes(clean_zip: Path, tmp_path: Path):
    code, out = run_script(str(clean_zip), "--extract-to", str(tmp_path / "empty"))
    assert code == 0, out
    assert "PASS" in out


def test_missing_archive_fails(tmp_path: Path):
    code, out = run_script(str(tmp_path / "missing.tar.gz"))
    assert code == 1
    assert "not found" in out.lower()


def test_unsupported_format_fails(tmp_path: Path):
    bogus = tmp_path / "bogus.rar"
    bogus.write_bytes(b"not a real rar")
    code, out = run_script(str(bogus))
    assert code == 1
    assert "unsupported" in out.lower()


# ---------------------------------------------------------------------------
# Copy-claim refusal
# ---------------------------------------------------------------------------


def test_claim_tar_basename_refused(claim_tar_basename: Path, tmp_path: Path):
    code, out = run_script(str(claim_tar_basename), "--extract-to", str(tmp_path / "empty"))
    assert code == 1
    assert "FAIL" in out
    assert "copy-claim" in out.lower()


def test_claim_tar_pax_key_refused(claim_tar_pax_key: Path, tmp_path: Path):
    code, out = run_script(str(claim_tar_pax_key), "--extract-to", str(tmp_path / "empty"))
    assert code == 1
    assert "FAIL" in out
    assert "copy-claim" in out.lower()


def test_claim_tar_pax_value_refused(claim_tar_pax_value: Path, tmp_path: Path):
    code, out = run_script(str(claim_tar_pax_value), "--extract-to", str(tmp_path / "empty"))
    assert code == 1
    assert "FAIL" in out
    assert "copy-claim" in out.lower()


def test_claim_zip_basename_refused(claim_zip_basename: Path, tmp_path: Path):
    code, out = run_script(str(claim_zip_basename), "--extract-to", str(tmp_path / "empty"))
    assert code == 1
    assert "FAIL" in out
    assert "copy-claim" in out.lower()


# ---------------------------------------------------------------------------
# Unsafe path refusal (traversal + absolute)
# ---------------------------------------------------------------------------


def test_traversal_tar_refused(traversal_tar: Path, tmp_path: Path):
    code, out = run_script(str(traversal_tar), "--extract-to", str(tmp_path / "empty"))
    assert code == 1
    assert "FAIL" in out
    assert "unsafe" in out.lower()


def test_absolute_tar_refused(absolute_tar: Path, tmp_path: Path):
    code, out = run_script(str(absolute_tar), "--extract-to", str(tmp_path / "empty"))
    assert code == 1
    assert "FAIL" in out
    assert "unsafe" in out.lower()


def test_traversal_zip_refused(traversal_zip: Path, tmp_path: Path):
    code, out = run_script(str(traversal_zip), "--extract-to", str(tmp_path / "empty"))
    assert code == 1
    assert "FAIL" in out
    assert "unsafe" in out.lower()


def test_absolute_zip_refused(absolute_zip: Path, tmp_path: Path):
    code, out = run_script(str(absolute_zip), "--extract-to", str(tmp_path / "empty"))
    assert code == 1
    assert "FAIL" in out
    assert "unsafe" in out.lower()


# ---------------------------------------------------------------------------
# Unsafe symlink/hardlink refusal
# ---------------------------------------------------------------------------


def test_escaping_symlink_tar_refused(escaping_symlink_tar: Path, tmp_path: Path):
    code, out = run_script(str(escaping_symlink_tar), "--extract-to", str(tmp_path / "empty"))
    assert code == 1
    assert "FAIL" in out
    assert "unsafe" in out.lower()


def test_internal_symlink_tar_passes(internal_symlink_tar: Path, tmp_path: Path):
    """Internal symlink should NOT be flagged unsafe."""
    code, out = run_script(str(internal_symlink_tar), "--extract-to", str(tmp_path / "empty"))
    assert code == 0, out


def test_escaping_hardlink_tar_refused(escaping_hardlink_tar: Path, tmp_path: Path):
    code, out = run_script(str(escaping_hardlink_tar), "--extract-to", str(tmp_path / "empty"))
    assert code == 1
    assert "FAIL" in out
    assert "unsafe" in out.lower()


# ---------------------------------------------------------------------------
# Overwrite conflict (existing file, directory, broken symlink)
# ---------------------------------------------------------------------------


def test_conflict_existing_file_refused(conflict_tar: Path, tmp_path: Path):
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "data.txt").write_text("existing")
    code, out = run_script(str(conflict_tar), "--extract-to", str(dest))
    assert code == 1
    assert "FAIL" in out
    assert "overwrite" in out.lower()


def test_conflict_existing_dir_refused(conflict_dir_on_disk: Path, tmp_path: Path):
    code, out = run_script(
        str(conflict_dir_on_disk), "--extract-to", str(tmp_path / "dest_dir")
    )
    assert code == 1
    assert "FAIL" in out
    assert "overwrite" in out.lower()


def test_conflict_broken_symlink_refused(conflict_broken_symlink: Path, tmp_path: Path):
    dest = tmp_path / "dest_link"
    dest.mkdir()
    (dest / "data.txt").symlink_to(tmp_path / "nonexistent")
    code, out = run_script(str(conflict_broken_symlink), "--extract-to", str(dest))
    assert code == 1
    assert "FAIL" in out
    assert "overwrite" in out.lower()


# ---------------------------------------------------------------------------
# Integrity / corrupt: zip CRC (--go only)
# ---------------------------------------------------------------------------


def test_corrupt_zip_go_refuses(corrupt_zip: Path, tmp_path: Path):
    """--go on a zip with a corrupted member must FAIL with 'corrupt'."""
    code, out = run_script(str(corrupt_zip), "--go", "--extract-to", str(tmp_path / "empty"))
    assert code == 1
    assert "corrupt" in out.lower()


def test_corrupt_zip_dry_run_passes(corrupt_zip: Path, tmp_path: Path):
    """dry-run skips the full CRC read; a corrupt zip should PASS."""
    code, out = run_script(str(corrupt_zip), "--extract-to", str(tmp_path / "empty"))
    assert code == 0, out


# ---------------------------------------------------------------------------
# Empty archives
# ---------------------------------------------------------------------------


def test_empty_tar_passes(empty_tar: Path, tmp_path: Path):
    code, out = run_script(str(empty_tar), "--extract-to", str(tmp_path / "empty"))
    assert code == 0, out
    assert "PASS" in out


def test_empty_zip_passes(empty_zip: Path, tmp_path: Path):
    code, out = run_script(str(empty_zip), "--extract-to", str(tmp_path / "empty"))
    assert code == 0, out
    assert "PASS" in out


# ---------------------------------------------------------------------------
# --go semantics: full verification vs metadata-only
# ---------------------------------------------------------------------------


def test_go_with_conflict_marker_absent(conflict_tar: Path, tmp_path: Path):
    """When --go is used, conflict messages must not carry the '(dry-run)' prefix."""
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "data.txt").write_text("existing")
    code, out = run_script(str(conflict_tar), "--go", "--extract-to", str(dest))
    assert code == 1
    assert "(dry-run)" not in out


def test_dry_run_with_conflict_marker_present(conflict_tar: Path, tmp_path: Path):
    """Default dry-run prefixes conflict items with '(dry-run)'."""
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "data.txt").write_text("existing")
    code, out = run_script(str(conflict_tar), "--extract-to", str(dest))
    assert code == 1
    assert "(dry-run)" in out


# ---------------------------------------------------------------------------
# No-mkdir: extract_to never created if it does not already exist
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["--dry-run", "--go"])
def test_no_mkdir_when_dest_missing(clean_tar: Path, tmp_path: Path, mode: str):
    """If --extract-to points at a path that does not exist, the script must
    NOT create it; only stat existing paths."""
    missing = tmp_path / "nonexistent_verify_dir"
    code, out = run_script(str(clean_tar), mode, "--extract-to", str(missing))
    assert code == 0, out
    assert not missing.exists()


@pytest.mark.parametrize("mode", ["--dry-run", "--go"])
def test_tar_rejects_bad_second_header(tmp_path: Path, mode: str):
    archive = tmp_path / "bad.tar"
    with tarfile.open(archive, "w") as tf:
        tf.addfile(tarfile.TarInfo("first"))
        tf.addfile(tarfile.TarInfo("second"))
    content = bytearray(archive.read_bytes())
    content[tarfile.BLOCKSIZE] ^= 1
    archive.write_bytes(content)
    code, out = run_script(str(archive), mode)
    assert code == 1, out
    assert "unreadable tar" in out


def test_zip_checks_first_duplicate(tmp_path: Path):
    archive = tmp_path / "duplicate.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("duplicate.txt", b"first payload")
        with pytest.warns(UserWarning, match="Duplicate name"):
            zf.writestr("duplicate.txt", b"second payload")
    archive.write_bytes(archive.read_bytes().replace(b"first payload", b"wrong payload"))
    code, out = run_script(str(archive), "--go")
    assert code == 1, out
    assert "CRC" in out


def test_destination_rejects_symlink_parent(tmp_path: Path):
    archive = tmp_path / "nested.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("nested/missing.txt", "content")
    destination = tmp_path / "dest"
    destination.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (destination / "nested").symlink_to(outside, target_is_directory=True)
    code, out = run_script(str(archive), "--extract-to", str(destination))
    assert code == 1, out
    assert "not a real directory" in out
    assert not (outside / "missing.txt").exists()


@pytest.mark.parametrize(("size", "exit_code"), [(4096, 0), (4097, 1)])
def test_zip_symlink_target_size(tmp_path: Path, size: int, exit_code: int):
    archive = tmp_path / "link.zip"
    info = zipfile.ZipInfo("link")
    info.create_system = 3
    info.external_attr = 0o120777 << 16
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr(info, b"a" * size)
    code, out = run_script(str(archive))
    assert code == exit_code, out
    if exit_code:
        assert "oversized symlink target" in out


def test_tar_duplicate_member_flagged(tmp_path: Path):
    archive = tmp_path / "dup.tar"
    with tarfile.open(archive, "w") as tf:
        for _ in range(2):
            info = tarfile.TarInfo("dup.txt")
            data = b"payload"
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    code, out = run_script(str(archive))
    assert code == 1, out
    assert "duplicate member name" in out
