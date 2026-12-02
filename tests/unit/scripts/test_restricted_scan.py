"""Tests for restricted_scan.py — offline, read-only classification (#239)."""

from __future__ import annotations

import json

import pytest

from reachy_subconscious_expression_app.scripts import restricted_scan as rs


@pytest.mark.parametrize(
    "path,category",
    [
        ("reachy/.env", "env"),
        ("config/credentials.json", "credentials"),
        ("logs/app.log", "logs"),
        ("backup/app-git-all-refs.bundle", "source_backup"),
        ("models/yolov8n-pose.pt", "weights"),
        ("audio/clip.wav", "audio"),
        ("camera/frame.jpg", "images"),
    ],
)
def test_classify_flags_restricted(path, category):
    assert rs.classify(path) == category


@pytest.mark.parametrize("path", ["README.md", "src/app.py", "docs/x.rst"])
def test_classify_allows_clean(path):
    assert rs.classify(path) is None


def test_manifest_with_restricted_artifact_fails_closed(tmp_path):
    manifest = tmp_path / "m.json"
    manifest.write_text(json.dumps({"archives": [
        {"name": "a", "path": "/srv/reachy/.env"},
        {"name": "b", "path": "/srv/reachy/app.bundle"},
    ]}))
    assert rs.main(["--manifest", str(manifest)]) == 1


def test_clean_manifest_passes(tmp_path):
    manifest = tmp_path / "m.json"
    manifest.write_text(json.dumps({"paths": ["/srv/reachy/README.md"]}))
    assert rs.main(["--manifest", str(manifest)]) == 0


def test_scan_dir_flags_and_passes(tmp_path):
    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "secret.key").write_text("x")
    assert rs.main(["--scan", str(bad)]) == 1

    good = tmp_path / "good"
    good.mkdir()
    (good / "app.py").write_text("x")
    assert rs.main(["--scan", str(good)]) == 0


def test_requires_manifest_or_scan():
    assert rs.main([]) == 2