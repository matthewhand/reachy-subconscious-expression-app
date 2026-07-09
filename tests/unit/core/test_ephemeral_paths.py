"""Ephemeral IPC path registry — structure + env resolution."""

from __future__ import annotations

from pathlib import Path

import pytest

from reachy_subconscious_expression_app.core import ephemeral_paths as ep


def test_registry_nonempty_and_sorted_names():
    names = ep.known_names()
    assert names
    assert names == sorted(names)
    assert set(names) == set(ep.EPHEMERAL_PATHS)


def test_every_entry_has_env_and_default():
    required = ("default", "env", "writer", "reader", "purpose", "ephemeral")
    for name, entry in ep.EPHEMERAL_PATHS.items():
        for key in required:
            assert key in entry, f"{name} missing {key}"
        assert isinstance(entry["env"], str) and entry["env"].strip(), (
            f"{name} env must be a non-empty string"
        )
        default = entry["default"]
        assert isinstance(default, str) and default.startswith("/"), (
            f"{name} default must be absolute path string, got {default!r}"
        )
        assert entry["ephemeral"] is True, f"{name} should be ephemeral"
        # Defaults stay on tmpfs-friendly roots for IPC compatibility.
        assert default.startswith("/tmp/") or default.startswith("/dev/shm/"), (
            f"{name} default should be under /tmp or /dev/shm, got {default!r}"
        )


def test_path_for_uses_default_when_env_unset(monkeypatch):
    monkeypatch.delenv(ep.env_for("guardian_state"), raising=False)
    assert ep.path_for("guardian_state") == ep.default_for("guardian_state")
    assert ep.path_for("guardian_state") == Path(
        "/tmp/reachy-guardian-state.json"
    )


def test_path_for_honours_env_override(monkeypatch, tmp_path):
    override = tmp_path / "custom-guardian-state.json"
    monkeypatch.setenv(ep.env_for("guardian_state"), str(override))
    assert ep.path_for("guardian_state") == override


def test_announce_marker_registered_and_resolvable(monkeypatch, tmp_path):
    """announce_marker is part of the registry; live API remains announce_marker.py."""
    assert "announce_marker" in ep.EPHEMERAL_PATHS
    assert ep.env_for("announce_marker") == "REACHY_ANNOUNCE_MARKER_FILE"
    assert ep.default_for("announce_marker") == Path("/tmp/announce/last.ts")
    p = tmp_path / "last.ts"
    monkeypatch.setenv("REACHY_ANNOUNCE_MARKER_FILE", str(p))
    assert ep.path_for("announce_marker") == p


def test_unknown_name_raises():
    with pytest.raises(KeyError, match="unknown ephemeral path"):
        ep.path_for("not_a_real_path_name")
