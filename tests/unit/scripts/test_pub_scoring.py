"""Tests for pub_scoring.py (#258 publication readiness rubric)."""

from __future__ import annotations

import json
from pathlib import Path

from reachy_subconscious_expression_app.scripts import pub_scoring as ps


CATEGORIES = list(ps.CATEGORY_ORDER)


def _write_bundle(evidence_dir: Path, category: str, bundle: str, passed: int, total: int) -> None:
    d = evidence_dir / category / bundle
    d.mkdir(parents=True, exist_ok=True)
    (d / "manifest.json").write_text(json.dumps({"passed": passed, "total": total}))


def _full_evidence(evidence_dir: Path, passing_bundles: dict[str, int]) -> None:
    """Create evidence with the given number of passing bundles per category."""
    for cat in CATEGORIES:
        n = passing_bundles.get(cat, 0)
        for i, bundle in enumerate(ps.BUNDLE_LABELS):
            if i < n:
                _write_bundle(evidence_dir, cat, bundle, passed=3, total=3)
            else:
                _write_bundle(evidence_dir, cat, bundle, passed=0, total=3)


class TestWeights:
    def test_weights_sum_to_100(self):
        assert sum(ps.CATEGORY_WEIGHTS.values()) == 100

    def test_expected_weights(self):
        assert ps.CATEGORY_WEIGHTS["Safety"] == 30
        assert ps.CATEGORY_WEIGHTS["Core behavior"] == 25
        assert ps.CATEGORY_WEIGHTS["Usability and accessibility"] == 15
        assert ps.CATEGORY_WEIGHTS["Installation and recovery"] == 15
        assert ps.CATEGORY_WEIGHTS["Security, privacy and licensing"] == 15

    def test_category_order_covers_all_weights(self):
        assert set(ps.CATEGORY_ORDER) == set(ps.CATEGORY_WEIGHTS)

    def test_five_bundles_per_category(self):
        assert len(ps.BUNDLE_LABELS) == 5


class TestCategoryScore:
    def test_all_bundles_pass(self):
        assert ps._category_score(5) == 1.0

    def test_no_bundles_pass(self):
        assert ps._category_score(0) == 0.0

    def test_three_of_five(self):
        assert ps._category_score(3) == 0.6

    def test_zero_total_is_zero(self):
        assert ps._category_score(3, 0) == 0.0


class TestWeightedTotal:
    def test_perfect_score_is_100(self):
        scores = {cat: 1.0 for cat in CATEGORIES}
        assert ps._weighted_total(scores) == 100.0

    def test_zero_score_is_zero(self):
        scores = {cat: 0.0 for cat in CATEGORIES}
        assert ps._weighted_total(scores) == 0.0

    def test_first_attainable_passing_total_is_91(self):
        """4/5 everywhere gives 80; 5/5 in the 30- and 25-point categories adds 11."""
        scores = {cat: 4 / 5 for cat in CATEGORIES}
        scores["Safety"] = 1.0
        scores["Core behavior"] = 1.0
        assert ps._weighted_total(scores) == 91.0

    def test_weighted_total_rounds_to_two_decimals(self):
        scores = {cat: 3 / 5 for cat in CATEGORIES}
        total = ps._weighted_total(scores)
        assert total == 60.0

    def test_missing_category_scores_as_zero(self):
        assert ps._weighted_total({}) == 0.0


class TestMandatoryGates:
    def test_all_categories_four_or_more_passes(self):
        results = {cat: {"passed": 4, "total": 5} for cat in CATEGORIES}
        assert ps._check_mandatory_gates(results) is True

    def test_one_category_below_four_fails(self):
        results = {cat: {"passed": 4, "total": 5} for cat in CATEGORIES}
        results["Safety"] = {"passed": 3, "total": 5}
        assert ps._check_mandatory_gates(results) is False

    def test_all_five_passes_each(self):
        results = {cat: {"passed": 5, "total": 5} for cat in CATEGORIES}
        assert ps._check_mandatory_gates(results) is True


class TestComputeScore:
    def test_empty_evidence_is_unscored_no_go(self, tmp_path: Path):
        report = ps.compute_score(tmp_path)
        assert report["weighted_total"] == 0.0
        assert report["status"] == "NO-GO"
        assert report["all_mandatory_gates_pass"] is False

    def test_missing_category_counts_zero(self, tmp_path: Path):
        _full_evidence(tmp_path, {cat: 5 for cat in CATEGORIES})
        for d in (tmp_path / "Safety").iterdir():
            for f in d.iterdir():
                f.unlink()
            d.rmdir()
        (tmp_path / "Safety").rmdir()
        report = ps.compute_score(tmp_path)
        assert report["category_results"]["Safety"]["passed"] == 0
        assert report["status"] == "NO-GO"

    def test_full_evidence_passes(self, tmp_path: Path):
        _full_evidence(tmp_path, {cat: 5 for cat in CATEGORIES})
        report = ps.compute_score(tmp_path)
        assert report["weighted_total"] == 100.0
        assert report["status"] == "PASS"
        assert report["all_mandatory_gates_pass"] is True

    def test_partial_evidence_scores_weighted_total(self, tmp_path: Path):
        _full_evidence(tmp_path, {"Safety": 5, "Core behavior": 5, "Usability and accessibility": 0,
                                  "Installation and recovery": 0, "Security, privacy and licensing": 0})
        report = ps.compute_score(tmp_path)
        assert report["weighted_total"] == 55.0
        assert report["status"] == "NO-GO"

    def test_bundle_with_partial_checks_earns_no_point(self, tmp_path: Path):
        """A bundle earns a point only when EVERY check passes."""
        _write_bundle(tmp_path, "Safety", "A", passed=2, total=3)
        report = ps.compute_score(tmp_path)
        assert report["category_results"]["Safety"]["passed"] == 0
        assert report["category_scores"]["Safety"] == 0.0

    def test_bundle_with_all_checks_passed_earns_point(self, tmp_path: Path):
        _write_bundle(tmp_path, "Safety", "A", passed=3, total=3)
        report = ps.compute_score(tmp_path)
        assert report["category_results"]["Safety"]["passed"] == 1

    def test_threshold_boundary_below_90_is_no_go(self, tmp_path: Path):
        """80/100 (4/5 everywhere) is below the threshold."""
        _full_evidence(tmp_path, {cat: 4 for cat in CATEGORIES})
        report = ps.compute_score(tmp_path)
        assert report["weighted_total"] == 80.0
        assert report["status"] == "NO-GO"

    def test_first_attainable_passing_total_passes(self, tmp_path: Path):
        """91/100 (Safety and Core 5/5, rest 4/5) with all gates passing is a PASS."""
        _full_evidence(tmp_path, {"Safety": 5, "Core behavior": 5, "Usability and accessibility": 4,
                                  "Installation and recovery": 4, "Security, privacy and licensing": 4})
        report = ps.compute_score(tmp_path)
        assert report["weighted_total"] == 91.0
        assert report["status"] == "PASS"

    def test_high_score_without_gates_is_no_go(self, tmp_path: Path):
        """Hard gates cannot be offset by extra points elsewhere."""
        _full_evidence(tmp_path, {"Safety": 5, "Core behavior": 5, "Usability and accessibility": 5,
                                  "Installation and recovery": 2, "Security, privacy and licensing": 5})
        report = ps.compute_score(tmp_path)
        assert report["weighted_total"] > 90
        assert report["all_mandatory_gates_pass"] is False
        assert report["status"] == "NO-GO"

    def test_corrupt_manifest_is_not_a_pass(self, tmp_path: Path):
        d = tmp_path / "Safety" / "A"
        d.mkdir(parents=True)
        (d / "manifest.json").write_text("{not json")
        report = ps.compute_score(tmp_path)
        assert report["category_results"]["Safety"]["passed"] == 0

    def test_missing_bundle_dir_is_not_a_pass(self, tmp_path: Path):
        (tmp_path / "Safety" / "A").mkdir(parents=True)
        report = ps.compute_score(tmp_path)
        assert report["category_results"]["Safety"]["passed"] == 0

    def test_zero_total_manifest_with_passed_count(self, tmp_path: Path):
        """passed>0 with no declared total counts as a pass."""
        _write_bundle(tmp_path, "Safety", "A", passed=1, total=0)
        report = ps.compute_score(tmp_path)
        assert report["category_results"]["Safety"]["passed"] == 1


class TestMain:
    def test_main_writes_json_report(self, tmp_path: Path):
        evidence = tmp_path / "evidence"
        evidence.mkdir()
        _full_evidence(evidence, {cat: 5 for cat in CATEGORIES})
        out = tmp_path / "report.json"
        rc = ps.main(["--evidence-dir", str(evidence), "--output", str(out)])
        assert rc == 0
        data = json.loads(out.read_text())
        assert data["weighted_total"] == 100.0
        assert data["status"] == "PASS"

    def test_main_prints_json_when_no_output(self, tmp_path: Path, capsys):
        evidence = tmp_path / "evidence"
        evidence.mkdir()
        rc = ps.main(["--evidence-dir", str(evidence)])
        assert rc == 1
        out = capsys.readouterr().out
        data = json.loads(out)
        assert data["status"] == "NO-GO"
        assert data["weighted_total"] == 0.0

    def test_main_exit_code_one_on_no_go(self, tmp_path: Path):
        evidence = tmp_path / "evidence"
        evidence.mkdir()
        rc = ps.main(["--evidence-dir", str(evidence), "--output", str(tmp_path / "r.json")])
        assert rc == 1


class TestReportShape:
    def test_report_has_required_fields(self, tmp_path: Path):
        report = ps.compute_score(tmp_path)
        for key in ("weighted_total", "threshold", "status", "all_mandatory_gates_pass",
                    "category_scores", "category_results"):
            assert key in report

    def test_threshold_is_90(self, tmp_path: Path):
        assert ps.compute_score(tmp_path)["threshold"] == 90.0

    def test_status_values_are_pass_or_no_go(self, tmp_path: Path):
        assert ps.compute_score(tmp_path)["status"] in ("PASS", "NO-GO")
