#!/usr/bin/env python3
"""Verify an installed Reachy voice wheel without starting the app or audio."""

from __future__ import annotations

import argparse
import hashlib
from importlib.metadata import distribution, version
import json
from pathlib import Path
import sys
from zipfile import ZipFile


PACKAGE = "reachy_subconscious_expression_app"


def verify(wheel: Path) -> dict:
    installed = distribution(PACKAGE)
    root = installed.locate_file("").resolve()
    with ZipFile(wheel) as archive:
        members = [item for item in archive.infolist()
                   if item.filename.startswith(f"{PACKAGE}/") and not item.is_dir()]
        if not members:
            raise ValueError("wheel has no Reachy app files")
        paths = {member.filename for member in members}
        if len(paths) != len(members):
            raise ValueError("wheel contains duplicate Reachy app files")
        (metadata_path,) = (name for name in archive.namelist()
                            if name.endswith(".dist-info/METADATA"))
        for name in ("METADATA", "entry_points.txt"):
            wheel_data = archive.read(f"{metadata_path.rsplit('/', 1)[0]}/{name}")
            if installed.read_text(name) != wheel_data.decode("utf-8"):
                raise ValueError(f"installed {name} differs from the wheel")
        for member in members:
            path = (root / member.filename).resolve()
            if not path.is_relative_to(root / PACKAGE):
                raise ValueError("wheel contains a path outside the app package")
            if not path.is_file() or path.read_bytes() != archive.read(member):
                raise ValueError(f"installed file differs from wheel: {member.filename}")

    from reachy_mini.apps.app import ReachyMiniApp
    from reachy_subconscious_expression_app.wakewords import registry

    package_dir = root / PACKAGE
    if not Path(registry.__file__).resolve().is_relative_to(package_dir):
        raise ValueError("imported wake registry does not come from the installed wheel")
    (entry,) = installed.entry_points.select(group="reachy_mini_apps", name=PACKAGE)
    app = entry.load()
    if not issubclass(app, ReachyMiniApp):
        raise ValueError("daemon entry point is not a ReachyMiniApp")
    if not Path(sys.modules[app.__module__].__file__).resolve().is_relative_to(package_dir):
        raise ValueError("imported daemon app does not come from the installed wheel")

    inventory = registry.list_models()
    detectors = {}
    for name in (registry.DEFAULT_WAKE, registry.STOP_WORD_NAME):
        model = inventory.get(name)
        if model is None or model.library != "microWakeWord":
            raise ValueError(f"required microWakeWord detector is missing: {name}")
        for path in (model.config_path, model.weights_path):
            member = path.resolve().relative_to(root).as_posix()
            if member not in paths:
                raise ValueError(f"detector file absent from wheel: {member}")
        with model.weights_path.open("rb") as stream:
            weight_digest = hashlib.file_digest(stream, "sha256").hexdigest()
        registry.load(name)
        detectors[name] = weight_digest

    with wheel.open("rb") as stream:
        wheel_digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return {
        "version": installed.version,
        "sdk_version": version("reachy-mini"),
        "detector_runtime": version("pymicro-wakeword"),
        "sha256": wheel_digest,
        "detectors": detectors,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel", type=Path)
    args = parser.parse_args()
    try:
        receipt = verify(args.wheel)
    except Exception as exc:
        print(f"Voice wheel verification failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(receipt, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
