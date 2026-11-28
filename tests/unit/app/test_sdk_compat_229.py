"""Offline SDK/ROS2 compatibility tests for issue #229.

These tests run against the CURRENT source and pinned dependencies only.
They do NOT install SDK 1.14.0 — they verify that the documented
compatibility evidence (docs/SDK_ROS2_COMPATIBILITY.md) covers every
acceptance item in issue #229 and that the offline regression suite is
in place.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest


DOC = Path("docs/SDK_ROS2_COMPATIBILITY.md")


@pytest.fixture(scope="module")
def doc() -> str:
    return DOC.read_text()


class TestSDKCompatibilityPlan:
    """Verify the documented compatibility evidence exists."""

    def test_sdk_compatibility_doc_exists(self, doc: str):
        # Both SDK versions tested
        assert "1.8.4" in doc
        assert "1.14.0" in doc
        # Published wheel SHA-256 hashes
        assert "75e73b4c64110514df4a0457784fc4bb86e7a076fb11d55e4361da64afcd8ed9" in doc
        assert "7fc5fb12d209d59ee053590ac43f13ee712c9906793b00f733bef67f554f77b9" in doc
        # Entry-point group and app registration contract
        assert "reachy_mini_apps" in doc
        assert "ReachyMiniApp" in doc
        # Offline test command documented
        assert "pytest" in doc

    def test_pyproject_entry_point_matches_doc(self):
        content = Path("pyproject.toml").read_text()
        assert (
            'reachy_subconscious_expression_app = '
            '"reachy_subconscious_expression_app.main:ReachySubconsciousExpressionApp"'
        ) in content

    def test_offline_test_suite_modules_exist(self):
        """The test modules listed in the doc must exist on disk."""
        test_modules = [
            "tests/unit/app/test_daemon_app.py",
            "tests/unit/app/test_folded_app.py",
            "tests/unit/app/test_folded_ws_nocompress_212.py",
            "tests/unit/guardian/test_sdk_ws_compression_211.py",
            "tests/unit/guardian/test_daemon_idle_128.py",
            "tests/unit/core/test_motor_lock.py",
            "tests/unit/ros2/test_read_only_state.py",
            "tests/unit/conversation/test_pipecat_transport.py",
        ]
        missing = [tm for tm in test_modules if not Path(tm).is_file()]
        assert missing == [], f"Missing test modules: {missing}"

    def test_no_live_hardware_in_ros2_tests(self):
        """The ROS2 bridge tests must not import the robot SDK or hit live network."""
        for path in Path("tests/unit/ros2").glob("*.py"):
            content = path.read_text()
            assert "import reachy_mini" not in content, f"{path} imports the robot SDK"

    def test_current_dependency_versions_documented(self, doc: str):
        assert "NumPy" in doc
        assert "SciPy" in doc
        assert "FastAPI" in doc
        assert "Starlette" in doc

    def test_onnxruntime_arm64_wheel_documented(self, doc: str):
        assert "ONNX" in doc
        assert "ARM64" in doc

    def test_telemetry_and_daemon_access_documented(self, doc: str):
        assert "telemetry" in doc.lower()
        assert "daemon" in doc.lower()


class TestUpgradePlanCompleteness:
    """The upgrade plan must cover the six acceptance items from #229."""

    def test_audit_versions_pins_signatures(self, doc: str):
        assert "SHA-256" in doc
        assert "attestation" in doc.lower()

    def test_offline_tests_with_pinned_deps(self, doc: str):
        assert "isolated" in doc.lower()
        assert "environment" in doc.lower() or "venv" in doc.lower()

    def test_checked_backup_os_image_metadata(self, doc: str):
        assert "OS image" in doc
        assert "service" in doc.lower()

    def test_rollback_procedure(self, doc: str):
        assert "rollback" in doc.lower()
        assert "restore" in doc.lower() or "restoring" in doc.lower()

    def test_bootstrap_conflict_review(self, doc: str):
        assert "bootstrap" in doc.lower()
        assert "conflicts with the Pollen daemon" in doc
        assert "Docker" in doc
        assert "prune" in doc.lower()
        assert "audio" in doc.lower()

    def test_motor_ownership_decision_explicit(self, doc: str):
        assert "motor" in doc.lower() and "owner" in doc.lower()
        assert "facade" in doc.lower() or "native ROS" in doc

    def test_go_nogo_and_hold_status(self, doc: str):
        assert "118 passed" in doc  # documented offline check count
        assert "on hold" in doc.lower() or "remain on hold" in doc.lower()

    def test_disk_capacity_risk_documented(self, doc: str):
        assert "free space" in doc.lower() or "1.2 GB" in doc


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))