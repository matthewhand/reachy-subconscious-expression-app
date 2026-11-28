"""Tests for offhost_preserve.py (#239)."""

from __future__ import annotations

import hashlib
import json
import tempfile
from pathlib import Path

import pytest

from reachy_subconscious_expression_app.scripts import offhost_preserve as op


def _sha256_of(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


class TestArchiveEntry:
    def test_compute_sha256(self, tmp_path: Path):
        p = tmp_path / "test.txt"
        p.write_bytes(b"hello world")
        expected = _sha256_of(b"hello world")
        entry = op.ArchiveEntry(
            name="test", path=p, expected_sha256=expected, size_bytes=len(b"hello world")
        )
        assert entry.compute_sha256() == expected

    def test_verify_ok(self, tmp_path: Path):
        p = tmp_path / "test.txt"
        p.write_bytes(b"hello world")
        expected = _sha256_of(b"hello world")
        entry = op.ArchiveEntry(name="test", path=p, expected_sha256=expected)
        ok, actual = entry.verify()
        assert ok is True
        assert actual == expected

    def test_verify_mismatch(self, tmp_path: Path):
        p = tmp_path / "test.txt"
        p.write_bytes(b"hello world")
        wrong = "0" * 64
        entry = op.ArchiveEntry(name="test", path=p, expected_sha256=wrong)
        ok, actual = entry.verify()
        assert ok is False
        assert actual == _sha256_of(b"hello world")


class TestLoadManifest:
    def test_uses_default_when_no_manifest(self, monkeypatch):
        # Make sure the default paths don't exist so we just get the default structure
        monkeypatch.setattr(op, "DEFAULT_MANIFEST", [
            op.ArchiveEntry(name="a", path=Path("/nonexistent/a"), expected_sha256="x"),
            op.ArchiveEntry(name="b", path=Path("/nonexistent/b"), expected_sha256="y"),
        ])
        manifest = op.load_manifest(None)
        assert len(manifest) == 2
        assert manifest[0].name == "a"
        assert manifest[1].name == "b"

    def test_loads_from_json_file(self, tmp_path: Path):
        mf = tmp_path / "manifest.json"
        content = {
            "archives": [
                {"name": "arc1", "path": str(tmp_path / "arc1.tar.gz.enc"), "expected_sha256": "abc123", "size_bytes": 100},
                {"name": "arc2", "path": str(tmp_path / "arc2.tar.gz.enc"), "expected_sha256": "def456", "size_bytes": 200},
            ]
        }
        mf.write_text(json.dumps(content))
        manifest = op.load_manifest(mf)
        assert len(manifest) == 2
        assert manifest[0].name == "arc1"
        assert manifest[0].expected_sha256 == "abc123"
        assert manifest[0].size_bytes == 100


class TestRunPreservation:
    def test_dry_run_verifies_checksums(self, tmp_path: Path):
        # Create two test files with known content
        f1 = tmp_path / "arc1.bin"
        f1.write_bytes(b"content one")
        f2 = tmp_path / "arc2.bin"
        f2.write_bytes(b"content two")

        manifest = [
            op.ArchiveEntry(name="arc1", path=f1, expected_sha256=_sha256_of(b"content one")),
            op.ArchiveEntry(name="arc2", path=f2, expected_sha256=_sha256_of(b"content two")),
        ]

        report = op.run_preservation(manifest, destination="s3://bucket/path", dry_run=True)

        assert report.ok is True
        assert report.dry_run is True
        assert report.destination == "s3://bucket/path"
        assert len(report.errors) == 0
        assert len(report.archives) == 2
        assert report.archives[0].size_bytes == len(b"content one")
        assert report.archives[1].size_bytes == len(b"content two")

    def test_dry_run_detects_missing_file(self, tmp_path: Path):
        f1 = tmp_path / "exists.bin"
        f1.write_bytes(b"exists")
        f2 = tmp_path / "missing.bin"

        manifest = [
            op.ArchiveEntry(name="arc1", path=f1, expected_sha256=_sha256_of(b"exists")),
            op.ArchiveEntry(name="arc2", path=f2, expected_sha256="doesnotmatter"),
        ]

        report = op.run_preservation(manifest, destination="", dry_run=True)

        assert report.ok is False
        assert len(report.errors) == 1
        assert "missing" in report.errors[0]

    def test_dry_run_detects_checksum_mismatch(self, tmp_path: Path):
        f1 = tmp_path / "bad.bin"
        f1.write_bytes(b"actual content")

        manifest = [
            op.ArchiveEntry(name="arc1", path=f1, expected_sha256="0" * 64),
        ]

        report = op.run_preservation(manifest, destination="", dry_run=True)

        assert report.ok is False
        assert len(report.errors) == 1
        assert "checksum mismatch" in report.errors[0]

    def test_write_report_json(self, tmp_path: Path):
        f1 = tmp_path / "arc1.bin"
        f1.write_bytes(b"content")
        manifest = [op.ArchiveEntry(name="arc1", path=f1, expected_sha256=_sha256_of(b"content"))]

        report_path = tmp_path / "report.json"
        report = op.run_preservation(manifest, destination="s3://bucket", dry_run=True, report_path=report_path)

        assert report_path.exists()
        data = json.loads(report_path.read_text())
        assert data["dry_run"] is True
        assert data["destination"] == "s3://bucket"
        assert data["ok"] is True
        assert len(data["archives"]) == 1
        assert data["archives"][0]["name"] == "arc1"
        assert data["archives"][0]["verified"] is True


class TestMain:
    def test_verify_only_returns_zero_on_success(self, tmp_path: Path, monkeypatch, capsys):
        f1 = tmp_path / "arc1.bin"
        f1.write_bytes(b"content")
        monkeypatch.setattr(op, "DEFAULT_MANIFEST", [
            op.ArchiveEntry(name="arc1", path=f1, expected_sha256=_sha256_of(b"content")),
        ])

        rc = op.main(["--verify-only"])
        assert rc == 0

    def test_verify_only_returns_nonzero_on_missing(self, tmp_path: Path, monkeypatch):
        f1 = tmp_path / "missing.bin"
        monkeypatch.setattr(op, "DEFAULT_MANIFEST", [
            op.ArchiveEntry(name="arc1", path=f1, expected_sha256="x"),
        ])

        rc = op.main(["--verify-only"])
        assert rc == 1

    def test_execute_requires_dest(self, tmp_path: Path, monkeypatch, caplog):
        f1 = tmp_path / "arc1.bin"
        f1.write_bytes(b"content")
        monkeypatch.setattr(op, "DEFAULT_MANIFEST", [
            op.ArchiveEntry(name="arc1", path=f1, expected_sha256=_sha256_of(b"content")),
        ])

        rc = op.main(["--execute"])
        assert rc == 2
        assert any("requires --dest" in r.message for r in caplog.records)

    def test_execute_with_dest_dry_run(self, tmp_path: Path, monkeypatch, caplog):
        f1 = tmp_path / "arc1.bin"
        f1.write_bytes(b"content")
        monkeypatch.setattr(op, "DEFAULT_MANIFEST", [
            op.ArchiveEntry(name="arc1", path=f1, expected_sha256=_sha256_of(b"content")),
        ])

        rc = op.main(["--execute", "--dest", "s3://bucket/path"])
        assert rc == 0
        assert any("dry-run" in r.message.lower() or "execute" in r.message.lower() for r in caplog.records)

    def test_manifest_file_override(self, tmp_path: Path, monkeypatch, caplog):
        # Write a custom manifest
        f1 = tmp_path / "custom.bin"
        f1.write_bytes(b"custom content")
        mf = tmp_path / "custom_manifest.json"
        mf.write_text(json.dumps({
            "archives": [{"name": "custom", "path": str(f1), "expected_sha256": _sha256_of(b"custom content")}]
        }))

        rc = op.main(["--verify-only", "--manifest", str(mf)])
        assert rc == 0


class TestPreservationReport:
    def test_to_json_structure(self, tmp_path: Path):
        f1 = tmp_path / "arc1.bin"
        f1.write_bytes(b"content")
        manifest = [op.ArchiveEntry(name="arc1", path=f1, expected_sha256=_sha256_of(b"content"))]

        report = op.PreservationReport(archives=manifest, destination="test", dry_run=True)
        data = report.to_json()

        assert data["dry_run"] is True
        assert data["destination"] == "test"
        assert data["ok"] is True
        assert len(data["archives"]) == 1
        assert data["archives"][0]["name"] == "arc1"
        assert "expected_sha256" in data["archives"][0]
        assert "verified" in data["archives"][0]