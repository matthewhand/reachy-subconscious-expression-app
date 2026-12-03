"""Offline source contracts for daemon discovery and app presentation."""

from pathlib import Path
import tomllib

import yaml


ROOT = Path(__file__).resolve().parents[3]
APP = "reachy_subconscious_expression_app"


def test_daemon_registration_in_source():
    with (ROOT / "pyproject.toml").open("rb") as stream:
        project = tomllib.load(stream)["project"]
    # 0.0.2 was the first wheel version with daemon registration.
    assert tuple(map(int, project["version"].split("."))) >= (0, 0, 2)
    assert project["entry-points"]["reachy_mini_apps"] == {
        APP: f"{APP}.main:ReachySubconsciousExpressionApp",
    }


def test_publish_check_readme_front_matter():
    lines = (ROOT / "README.md").read_text(encoding="utf-8").splitlines()
    assert lines[0] == "---"
    end = lines.index("---", 1)
    metadata = yaml.safe_load("\n".join(lines[1:end]))
    assert metadata["title"]
    assert {"reachy_mini", "reachy_mini_python_app"} <= set(metadata["tags"])
