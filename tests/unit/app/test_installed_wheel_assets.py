"""The distributed wheel must retain runtime defaults, without source shadowing."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[3]
PACKAGE = "reachy_subconscious_expression_app"

# Deliberately independent of the package-data globs: dropping either group
# must fail this check rather than changing its expectation with the wheel.
BRIDGES = [
    "apis.guru", "asana", "box", "elevenlabs", "flyio", "getzep", "glama",
    "home_assistant", "netbox", "notion", "render", "slack", "virustotal",
    "wolframalpha",
]
SKILLS = [
    "announce_milestone", "describe_current_state", "engage_child_mode",
    "explain_your_features", "handoff_to_persona", "summarise_the_day",
    "switch_persona_by_context",
]


def _run(args, *, cwd, env):
    result = subprocess.run(
        args, cwd=cwd, env=env, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


@pytest.fixture(scope="module")
def installed_wheel(tmp_path_factory):
    work = tmp_path_factory.mktemp("installed-wheel")
    source = work / "build-source"
    source.mkdir()
    for name in ("pyproject.toml", "README.md", "LICENSE"):
        shutil.copy2(ROOT / name, source / name)
    shutil.copytree(
        ROOT / PACKAGE, source / PACKAGE,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    wheel_dir = work / "wheels"
    target = work / "installed"
    consumer = work / "consumer"
    consumer.mkdir()
    assert not consumer.resolve().is_relative_to(ROOT)
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith(("PYTHON", "REACHY_"))
    }
    for key, name in (
        ("HOME", "home"), ("XDG_STATE_HOME", "state"),
        ("XDG_CONFIG_HOME", "config"), ("XDG_CACHE_HOME", "cache"),
    ):
        directory = work / name
        directory.mkdir()
        env[key] = str(directory)
    env["PIP_CONFIG_FILE"] = os.devnull
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    _run(
        [sys.executable, "-I", "-m", "pip", "wheel", "--no-deps",
         "--no-build-isolation", "--no-index", "--wheel-dir", str(wheel_dir),
         str(source)],
        cwd=consumer, env=env,
    )
    wheels = list(wheel_dir.glob("*.whl"))
    assert len(wheels) == 1
    _run(
        [sys.executable, "-I", "-m", "pip", "install", "--no-deps",
         "--no-index", "--target", str(target), str(wheels[0])],
        cwd=consumer, env=env,
    )
    return target, consumer, env


def test_installed_daemon_entry_point(installed_wheel):
    from importlib.metadata import distributions

    target, _, _ = installed_wheel
    (distribution,) = distributions(path=[str(target)])
    (entry,) = distribution.entry_points.select(group="reachy_mini_apps")
    assert entry.name == PACKAGE
    assert entry.value == f"{PACKAGE}.main:ReachySubconsciousExpressionApp"
    module = Path(*entry.module.split(".")).with_suffix(".py")
    assert module.as_posix() in {str(path) for path in distribution.files}
    assert (target / module).is_file()


def test_installed_class_with_sdk(installed_wheel):
    target, consumer, env = installed_wheel
    probe = r"""
from importlib.metadata import distributions
from importlib.util import find_spec
from pathlib import Path
import sys

target = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(target))
if find_spec("reachy_mini") is None:
    print("SDK absent")
else:
    from reachy_mini.apps.app import ReachyMiniApp

    (distribution,) = distributions(path=[str(target)])
    (entry,) = distribution.entry_points.select(group="reachy_mini_apps")
    cls = entry.load()
    assert issubclass(cls, ReachyMiniApp)
    assert Path(sys.modules[cls.__module__].__file__).resolve().is_relative_to(target)
    print("SDK class loaded")
"""
    result = _run(
        [sys.executable, "-I", "-c", probe, str(target)], cwd=consumer, env=env,
    ).strip().splitlines()
    if result[-1] == "SDK absent":
        pytest.skip("The consumer interpreter has no Reachy Mini SDK")
    assert result[-1] == "SDK class loaded"


def test_installed_wheel_excludes_internal_tooling(installed_wheel):
    target, _, _ = installed_wheel
    assert not (target / PACKAGE / "scripts").exists()
    assert not (target / PACKAGE / "e2e_acceptance").exists()


# Run a new isolated interpreter outside both checkouts. Only the explicit
# wheel installation is added, never the repository or temporary build source.
SMOKE = r"""
import importlib
import json
from pathlib import Path
import sys

target = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(target))
package = importlib.import_module("reachy_subconscious_expression_app")
mcp = importlib.import_module(
    "reachy_subconscious_expression_app.integrations.mcp_registry"
)
skills_module = importlib.import_module(
    "reachy_subconscious_expression_app.identity.skills_registry"
)
for module in (package, mcp, skills_module):
    assert Path(module.__file__).resolve().is_relative_to(target), module.__file__
assert mcp.STARTER_FILE.resolve().is_relative_to(target)
assert skills_module.DEFAULT_SKILLS_DIR.resolve().is_relative_to(target)
state_path = Path(sys.argv[2])
before = state_path.read_bytes() if state_path.exists() else None
registry = mcp.MCPRegistry(state_path=state_path)
skills = skills_module.SkillRegistry()
if before is not None:
    assert state_path.read_bytes() == before, "Loading changed existing user state"
assert not skills.errors(), skills.errors()
assert all(skill.body.strip() for skill in skills.all())
ha = registry.get("home_assistant")
assert ha is not None
print(json.dumps({
    "bridges": sorted(item.id for item in registry.list_all()),
    "skills": sorted(item.frontmatter.name for item in skills.all()),
    "ha_enabled": ha.enabled,
    "ha_prompt": ha.prompt_fragment,
    "ha_filter": ha.tool_filter,
    "state": json.loads(state_path.read_text()),
}))
"""


@pytest.mark.parametrize("mode", ["fresh", "ha_override", "user_config"])
def test_installed_wheel_runtime_assets(installed_wheel, mode):
    target, consumer, env = installed_wheel
    state = consumer / f"{mode}.json"
    saved = None
    if mode != "fresh":
        saved = {"servers": {"home_assistant": {"enabled": True}}}
        if mode == "user_config":
            saved["servers"]["home_assistant"] = {
                "enabled": False, "prompt_fragment": "Keep my saved prompt.",
                "tool_filter": {"mode": "whitelist", "tools": ["get_states"]},
            }
            saved["custom"] = [{
                "id": "user_bridge", "command": "python",
                "args": ["custom_bridge.py"], "enabled": False,
            }]
        state.write_text(json.dumps(saved), encoding="utf-8")
    result = json.loads(_run(
        [sys.executable, "-I", "-c", SMOKE, str(target), str(state)],
        cwd=consumer, env=env,
    ))
    expected = sorted(BRIDGES + (["user_bridge"] if mode == "user_config" else []))
    assert result["bridges"] == expected
    assert result["skills"] == SKILLS
    assert result["ha_enabled"] is (mode != "user_config")
    if saved is not None:
        assert result["state"] == saved
    else:
        assert sorted(result["state"]["servers"]) == BRIDGES
        assert result["state"]["servers"]["home_assistant"]["enabled"] is True
    if mode == "user_config":
        assert result["ha_prompt"] == "Keep my saved prompt."
        assert result["ha_filter"] == {"mode": "whitelist", "tools": ["get_states"]}
