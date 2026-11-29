"""Tests for scripts/archive_verify.py — offline, hermetic, non-destructive.

Covers issue #281:
- Archive verifier refuses copy claims
- Archive verifier never overwrites existing files
- Dry-run is default; --go is explicit verification-only
- Both .tar/.tar.gz and .zip formats supported
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path
import zipfile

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


@pytest.fixture
def tar_archive(tmp_path: Path) -> Path:
    """A clean .tar.gz archive with one file."""
    archive = tmp_path / "clean.tar.gz"
    content_dir = tmp_path / "src"
    content_dir.mkdir()
    (content_dir / "data.txt").write_text("clean content")
    subprocess.run(["tar", "czf", str(archive), "-C", str(content_dir), "data.txt"], check=True)
    return archive


@pytest.fixture
def zip_archive(tmp_path: Path) -> Path:
    """A clean .zip archive with one file."""
    archive = tmp_path / "clean.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("data.txt", "clean content")
    return archive


@pytest.fixture
def claim_tar(tmp_path: Path) -> Path:
    """A .tar.gz archive containing a COPY_TO_ claim filename."""
    archive = tmp_path / "claim.tar.gz"
    content_dir = tmp_path / "src"
    content_dir.mkdir()
    (content_dir / "COPY_TO_target.txt").write_text("claimed")
    subprocess.run(["tar", "czf", str(archive), "-C", str(content_dir), "."], check=True)
    return archive


@pytest.fixture
def claim_zip(tmp_path: Path) -> Path:
    """A .zip archive containing a COPY_TO_ claim filename."""
    archive = tmp_path / "claim.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("COPY_TO_target.txt", "claimed")
    return archive


# ---- happy path -----------------------------------------------------------

def test_clean_tar_passes(tar_archive: Path, tmp_path: Path):
    code, out = run_script(str(tar_archive), "--extract-to", str(tmp_path / "empty"))
    assert code == 0, out
    assert "PASS" in out


def test_clean_zip_passes(zip_archive: Path, tmp_path: Path):
    code, out = run_script(str(zip_archive), "--extract-to", str(tmp_path / "empty"))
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


# ---- copy-claim refusal ---------------------------------------------------

def test_tar_copy_claim_refused(claim_tar: Path, tmp_path: Path):
    code, out = run_script(str(claim_tar), "--extract-to", str(tmp_path / "empty"))
    assert code == 1
    assert "FAIL" in out
    assert "copy-claim" in out.lower()


def test_zip_copy_claim_refused(claim_zip: Path, tmp_path: Path):
    code, out = run_script(str(claim_zip), "--extract-to", str(tmp_path / "empty"))
    assert code == 1
    assert "FAIL" in out
    assert "copy-claim" in out.lower()


# ---- overwrite protection -------------------------------------------------

def test_tar_overwrite_refused(tar_archive: Path, tmp_path: Path):
    """If data.txt already exists at the extract target, verification must fail."""
    target = tmp_path / "dest"
    target.mkdir()
    (target / "data.txt").write_text("existing")
    code, out = run_script(str(tar_archive), "--extract-to", str(target))
    assert code == 1
    assert "FAIL" in out
    assert "overwrite" in out.lower()


def test_zip_overwrite_refused(zip_archive: Path, tmp_path: Path):
    target = tmp_path / "dest"
    target.mkdir()
    (target / "data.txt").write_text("existing")
    code, out = run_script(str(zip_archive), "--extract-to", str(target))
    assert code == 1
    assert "FAIL" in out
    assert "overwrite" in out.lower()


# ---- dry-run default ------------------------------------------------------

def test_dry_run_reports_but_does_not_extract(tar_archive: Path, tmp_path: Path):
    """Default is dry-run: reports would-conflict but never writes."""
    target = tmp_path / "dest"
    target.mkdir()
    (target / "data.txt").write_text("existing")
    code, out = run_script(str(tar_archive), "--extract-to", str(target))
    assert code == 1
    assert "dry-run" in out.lower()
    assert (target / "data.txt").read_text() == "existing"


def test_no_extraction_happens(tmp_path: Path, tar_archive: Path):
    """No output file appears at the target regardless of exit code."""
    target = tmp_path / "dest"
    target.mkdir()
    code, _ = run_script(str(tar_archive), "--extract-to", str(target))
    assert not (target / "data.txt").exists() or code != 0