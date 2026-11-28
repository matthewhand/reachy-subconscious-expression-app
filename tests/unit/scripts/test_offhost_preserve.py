"""Source verification must not change archives or claim off-host preservation."""

import hashlib
import json
import stat

import pytest

from reachy_subconscious_expression_app.scripts import offhost_preserve as op


@pytest.fixture
def archive(tmp_path):
    source = tmp_path / "archive.enc"
    source.write_bytes(b"synthetic archive")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"archives": [
        {"name": "test", "path": str(source), "expected_sha256": digest},
    ]}))
    return source, digest, manifest


def test_source_verification_report(archive, tmp_path):
    source, digest, manifest = archive
    output = tmp_path / "report.json"
    assert op.main(["--manifest", str(manifest), "--report", str(output)]) == 0
    report = json.loads(output.read_text())
    assert report["ok"] and report["dry_run"]
    (entry,) = report["archives"]
    assert entry["verified"] and entry["actual_sha256"] == digest
    assert entry["size_bytes"] == source.stat().st_size
    assert stat.S_IMODE(output.stat().st_mode) == 0o600


@pytest.mark.parametrize("missing", [True, False])
def test_bad_source_still_produces_failure_report(archive, tmp_path, missing):
    source, _, manifest = archive
    if missing:
        source.unlink()
    else:
        source.write_bytes(b"changed")
    output = tmp_path / "report.json"
    assert op.main(["--manifest", str(manifest), "--report", str(output)]) == 1
    report = json.loads(output.read_text())
    assert not report["ok"] and not report["archives"][0]["verified"]
    assert report["errors"]


@pytest.mark.parametrize("symlink", [True, False])
def test_report_cannot_overwrite_source(archive, tmp_path, symlink):
    source, digest, manifest = archive
    output = source
    if symlink:
        output = tmp_path / "alias"
        output.symlink_to(source)
    assert op.main(["--manifest", str(manifest), "--report", str(output)]) == 2
    assert hashlib.sha256(source.read_bytes()).hexdigest() == digest


def test_execute_never_claims_success(archive, tmp_path):
    _, _, manifest = archive
    output = tmp_path / "report.json"
    assert op.main(["--manifest", str(manifest), "--report", str(output),
                    "--execute", "--dest", "s3://example"]) == 2
    assert not output.exists()


def test_manifest_is_required_and_must_not_be_empty(tmp_path):
    manifest = tmp_path / "manifest.json"
    assert op.main([]) == 2
    assert op.main(["--manifest", str(manifest)]) == 2
    manifest.write_text('{"archives": []}')
    assert op.main(["--manifest", str(manifest)]) == 2


def test_serializing_snapshot_does_not_reopen_archive(archive):
    source, digest, manifest = archive
    report = op.run_preservation(op.load_manifest(manifest), "", dry_run=True)
    source.unlink()
    assert report.to_json()["archives"][0]["actual_sha256"] == digest
