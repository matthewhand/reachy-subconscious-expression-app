"""Enforce an acyclic top-level subpackage import graph and clean core layer."""

from __future__ import annotations

import ast
from pathlib import Path

_PKG_ROOT = Path(__file__).resolve().parents[3] / "reachy_subconscious_expression_app"


def _top_level_cross_imports() -> dict[tuple[str, str], list[str]]:
    """Collect module-body imports between top-level subpackages (excluding TYPE_CHECKING)."""
    edges: dict[tuple[str, str], list[str]] = {}
    for py_path in sorted(_PKG_ROOT.rglob("*.py")):
        rel_parts = py_path.relative_to(_PKG_ROOT).parts
        if len(rel_parts) < 2:
            continue
        src_pkg = rel_parts[0]
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
        for node in tree.body:
            if isinstance(node, ast.ImportFrom):
                target_pkg = None
                if node.level > 0:
                    base = list(rel_parts[: -node.level])
                    if node.module:
                        base += node.module.split(".")
                    if base:
                        target_pkg = base[0]
                elif node.module and node.module.startswith("reachy_subconscious_expression_app."):
                    target_pkg = node.module.split(".")[1]
                if target_pkg and target_pkg != src_pkg and (_PKG_ROOT / target_pkg).is_dir():
                    edges.setdefault((src_pkg, target_pkg), []).append(
                        f"{py_path.relative_to(_PKG_ROOT)}:{node.lineno}: {ast.unparse(node)}"
                    )
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("reachy_subconscious_expression_app."):
                        target_pkg = alias.name.split(".")[1]
                        if target_pkg != src_pkg and (_PKG_ROOT / target_pkg).is_dir():
                            edges.setdefault((src_pkg, target_pkg), []).append(
                                f"{py_path.relative_to(_PKG_ROOT)}:{node.lineno}: import {alias.name}"
                            )
    return edges


def test_no_top_level_subpackage_two_cycles() -> None:
    edges = _top_level_cross_imports()
    cycles = [
        (a, b, edges[(a, b)], edges[(b, a)])
        for (a, b) in sorted(edges)
        if (b, a) in edges and a < b
    ]
    assert cycles == [], f"Top-level subpackage import cycles remain: {cycles}"


def test_core_has_no_top_level_imports_of_sibling_subpackages() -> None:
    edges = _top_level_cross_imports()
    outbound = {
        target: locs
        for (src, target), locs in sorted(edges.items())
        if src == "core"
    }
    assert outbound == {}, f"core/ must remain a bottom layer without top-level outbound imports: {outbound}"
