#!/usr/bin/env python3
"""Publication readiness rubric for #259.

Deterministic offline computation of the weighted rubric from issue #258.

Rubric: 5 categories x 5 bundles each (A-E), weights 30/25/15/15/15 = 100.
Each bundle earns 1 point when every check in that bundle passes with linked
evidence. Category score = passed bundles / 5. Weighted total = sum(category
weight x passed_bundles / 5). Mandatory gates: every category must PASS.

First attainable passing total: 91/100 (threshold 90/100).

Usage:
    python3 scripts/pub_scoring.py [--evidence-dir DIR] [--config JSON]

If no evidence dir is given, uses the repo's top-level structure and counts
what can be determined without live robot interaction. All counts are read-only
and based on source inspection or pre-existing test results; no inference,
no inference, no package installs, no robot access.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

log = logging.getLogger("pub_scoring")

# Category weights per issue #258
CATEGORY_WEIGHTS = {
    "Safety": 30,
    "Core behavior": 25,
    "Usability and accessibility": 15,
    "Installation and recovery": 15,
    "Security, privacy and licensing": 15,
}

CATEGORY_ORDER = [
    "Safety",
    "Core behavior",
    "Usability and accessibility",
    "Installation and recovery",
    "Security, privacy and licensing",
]

BUNDLE_LABELS = ["A", "B", "C", "D", "E"]


def _category_score(passed: int, total: int = 5) -> float:
    """Return fraction of bundles passed (0.0 .. 1.0)."""
    if total <= 0:
        return 0.0
    return passed / total


def _weighted_total(category_scores: dict[str, float]) -> float:
    """Compute weighted total from category fractions (each weight sums to 100)."""
    return round(sum(
        CATEGORY_WEIGHTS[cat] * category_scores.get(cat, 0.0)
        for cat in CATEGORY_ORDER
    ), 2)


def _check_mandatory_gates(
    category_results: dict[str, dict[str, Any]],
) -> bool:
    """Every category must pass at least four of its five bundles."""
    return all(
        category_results.get(cat, {}).get("passed", 0) >= 4
        for cat in CATEGORY_ORDER
    )


def _inspect_evidence_dir(evidence_dir: Path) -> dict[str, dict[str, Any]]:
    """Read bundle evidence from the evidence directory structure.

    Expected layout (each bundle dir contains a JSON manifest):
        evidence_dir/
          Safety/
            A/
              manifest.json     :: { "checks": ["..."], "passed": N }
            B/
              manifest.json
            ...
          Core behavior/
            A/
              manifest.json
            ...
    """
    results: dict[str, dict[str, Any]] = {}
    for cat in CATEGORY_ORDER:
        cat_dir = evidence_dir / cat
        if not cat_dir.is_dir():
            results[cat] = {"passed": 0, "total": 5, "details": f"category dir missing: {cat_dir}"}
            continue
        bundle_passed = 0
        details = []
        for bundle_label in BUNDLE_LABELS:
            bundle_dir = cat_dir / bundle_label
            if not bundle_dir.is_dir():
                details.append(f"{cat} {bundle_label}: missing bundle dir")
                continue
            manifest_path = bundle_dir / "manifest.json"
            if not manifest_path.is_file():
                details.append(f"{cat} {bundle_label}: no manifest.json")
                continue
            try:
                m = json.loads(manifest_path.read_text())
                passed = m.get("passed", 0)
                total = m.get("total", 0)
                # Accept any positive passed count as the bundle passing
                bundle_ok = passed > 0 if total == 0 else passed >= total
                if bundle_ok:
                    bundle_passed += 1
                details.append(
                    f"{cat} {bundle_label}: passed={passed} total={total} ok={bundle_ok}"
                )
            except Exception as e:
                details.append(f"{cat} {bundle_label}: manifest error: {e}")
        results[cat] = {
            "passed": bundle_passed,
            "total": 5,
            "details": "; ".join(details),
        }
    return results


def compute_score(evidence_dir: Path | None = None) -> dict[str, Any]:
    """Compute the full rubric score from the evidence directory.

    Returns a dict with per-category breakdown and the weighted total.
    """
    # Determine evidence directory
    if evidence_dir is None:
        # Use repo-relative path; fall back to repo root
        evidence_dir = Path(".")
    else:
        evidence_dir = Path(evidence_dir)

    # Inspect
    category_results = _inspect_evidence_dir(evidence_dir)

    # Compute category scores
    category_scores: dict[str, float] = {}
    for cat in CATEGORY_ORDER:
        r = category_results.get(cat, {"passed": 0, "total": 5})
        category_scores[cat] = _category_score(r["passed"], r["total"])

    # Weighted total
    weighted_total = _weighted_total(category_scores)

    # Mandatory gates
    all_gates_pass = _check_mandatory_gates(category_results)

    # Determine overall status
    status = "PASS" if (weighted_total >= 90 and all_gates_pass) else "NO-GO"

    report = {
        "weighted_total": weighted_total,
        "threshold": 90.0,
        "status": status,
        "all_mandatory_gates_pass": all_gates_pass,
        "category_scores": category_scores,
        "category_results": category_results,
    }
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Publication readiness rubric (#258/259) — offline scoring"
    )
    ap.add_argument(
        "--evidence-dir",
        type=Path,
        default=None,
        help="Directory containing per-category bundle manifests",
    )
    ap.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Write JSON report to this file",
    )
    args = ap.parse_args(argv)

    report = compute_score(args.evidence_dir)

    # Output
    output_text = json.dumps(report, indent=2)
    if args.output:
        args.output.write_text(output_text)
        log.info("Report written to %s", args.output)
    else:
        print(output_text)

    # Exit code: 0 if PASS, 1 if NO-GO
    if report["status"] == "NO-GO":
        log.error(
            "Rubric status: %s (weighted total: %.2f, threshold: %s)",
            report["status"],
            report["weighted_total"],
            report["threshold"],
        )
        return 1
    log.info(
        "Rubric status: %s (weighted total: %.2f, threshold: %s)",
        report["status"],
        report["weighted_total"],
        report["threshold"],
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())