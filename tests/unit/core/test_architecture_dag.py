"""Enforce an acyclic top-level subpackage import graph and clean core layer."""

from __future__ import annotations

import ast
from pathlib import Path

_PKG_ROOT = Path(__file__).resolve().parents[3] / "reachy_subconscious_expression_app"


def _walk_module_stmts(
    stmts: list[ast.stmt],
    src_pkg: str,
    rel_parts: tuple[str, ...],
    rel_path: Path,
    edges: dict[tuple[str, str], list[str]],
) -> None:
    for node in stmts:
        if isinstance(node, ast.If):
            if "TYPE_CHECKING" in ast.unparse(node.test):
                continue
            _walk_module_stmts(node.body, src_pkg, rel_parts, rel_path, edges)
            _walk_module_stmts(node.orelse, src_pkg, rel_parts, rel_path, edges)
        elif isinstance(node, ast.Try):
            _walk_module_stmts(node.body, src_pkg, rel_parts, rel_path, edges)
            for handler in node.handlers:
                _walk_module_stmts(handler.body, src_pkg, rel_parts, rel_path, edges)
            _walk_module_stmts(node.orelse, src_pkg, rel_parts, rel_path, edges)
            _walk_module_stmts(node.finalbody, src_pkg, rel_parts, rel_path, edges)
        elif isinstance(node, ast.ImportFrom):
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
                    f"{rel_path}:{node.lineno}: {ast.unparse(node)}"
                )
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("reachy_subconscious_expression_app."):
                    target_pkg = alias.name.split(".")[1]
                    if target_pkg != src_pkg and (_PKG_ROOT / target_pkg).is_dir():
                        edges.setdefault((src_pkg, target_pkg), []).append(
                            f"{rel_path}:{node.lineno}: import {alias.name}"
                        )


def _top_level_cross_imports() -> dict[tuple[str, str], list[str]]:
    """Collect module-level imports (including try/if blocks, excluding TYPE_CHECKING)."""
    edges: dict[tuple[str, str], list[str]] = {}
    for py_path in sorted(_PKG_ROOT.rglob("*.py")):
        rel_path = py_path.relative_to(_PKG_ROOT)
        rel_parts = rel_path.parts
        if len(rel_parts) < 2:
            continue
        src_pkg = rel_parts[0]
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
        _walk_module_stmts(tree.body, src_pkg, rel_parts, rel_path, edges)
    return edges


def test_no_top_level_subpackage_cycles() -> None:
    edges = _top_level_cross_imports()
    adj: dict[str, set[str]] = {}
    nodes: set[str] = set()
    for a, b in edges:
        adj.setdefault(a, set()).add(b)
        nodes.add(a)
        nodes.add(b)

    counter = [0]
    stack: list[str] = []
    on_stack: set[str] = set()
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    sccs: list[list[str]] = []

    def strongconnect(v: str) -> None:
        indices[v] = lowlink[v] = counter[0]
        counter[0] += 1
        stack.append(v)
        on_stack.add(v)
        for w in sorted(adj.get(v, ())):
            if w not in indices:
                strongconnect(w)
                lowlink[v] = min(lowlink[v], lowlink[w])
            elif w in on_stack:
                lowlink[v] = min(lowlink[v], indices[w])
        if lowlink[v] == indices[v]:
            comp: list[str] = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == v:
                    break
            if len(comp) > 1:
                sccs.append(sorted(comp))

    for v in sorted(nodes):
        if v not in indices:
            strongconnect(v)

    assert sccs == [], f"Module-level subpackage import cycles remain: {sccs}"


def test_core_has_no_top_level_imports_of_sibling_subpackages() -> None:
    edges = _top_level_cross_imports()
    outbound = {
        target: locs
        for (src, target), locs in sorted(edges.items())
        if src == "core"
    }
    assert outbound == {}, f"core/ must remain a bottom layer without top-level outbound imports: {outbound}"
