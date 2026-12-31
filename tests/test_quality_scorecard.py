"""质量评分卡必须只认可真实证据，并能拒绝缺失、低覆盖率和阻断依赖。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from scripts.quality_scorecard import (
    BRANCH_FLOOR,
    COVERAGE_FLOOR,
    DIMENSIONS,
    CommandResult,
    CoverageMetrics,
    build_checks,
    evaluate_scorecard,
    load_coverage,
    main,
    scorecard_document,
)


def passing_results() -> dict[str, CommandResult]:
    return {spec.id: CommandResult(spec.id, True, 0, 1) for spec in build_checks("webees/immich-cn")}


def passing_coverage() -> CoverageMetrics:
    return CoverageMetrics(combined=COVERAGE_FLOOR, statements=90.0, branches=BRANCH_FLOOR)


def criterion(scorecard: object, criterion_id: str) -> object:
    return next(item for item in scorecard.criteria if item.id == criterion_id)


def test_scorecard_reaches_full_score_only_when_every_metric_passes() -> None:
    scorecard = evaluate_scorecard(passing_results(), passing_coverage())

    assert scorecard.full_score
    assert scorecard.score == 100.0
    assert [dimension.id for dimension in scorecard.dimensions] == [item.id for item in DIMENSIONS]
    assert all(item.passed for item in scorecard.criteria)


def test_scorecard_does_not_treat_missing_evidence_as_passed() -> None:
    scorecard = evaluate_scorecard({}, None)

    assert not scorecard.full_score
    assert scorecard.score == 0.0
    assert all(not item.passed for item in scorecard.criteria)
    assert criterion(scorecard, "pytest").actual == "未执行"
    assert criterion(scorecard, "tests.coverage").actual == "无覆盖率报告"


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("combined", COVERAGE_FLOOR - 0.01),
        ("statements", 89.99),
        ("branches", BRANCH_FLOOR - 0.01),
    ),
)
def test_scorecard_marks_low_coverage_as_not_full(field: str, value: float) -> None:
    values = {"combined": 95.0, "statements": 95.0, "branches": 85.0}
    values[field] = value
    scorecard = evaluate_scorecard(passing_results(), CoverageMetrics(**values))

    assert not scorecard.full_score
    assert any(not item.passed for item in scorecard.criteria)


def test_scorecard_rejects_high_coverage_when_unit_tests_fail() -> None:
    results = passing_results()
    results["pytest"] = CommandResult("pytest", False, 1, 1, "测试失败")

    scorecard = evaluate_scorecard(results, passing_coverage())

    assert not scorecard.full_score
    assert not criterion(scorecard, "pytest").passed
    assert not criterion(scorecard, "tests.coverage").passed
    assert criterion(scorecard, "tests.coverage").score == 100.0


def test_scorecard_blocks_dependent_checks_when_smoke_fails() -> None:
    results = passing_results()
    results["smoke"] = CommandResult("smoke", False, 1, 1, "构建失败")

    scorecard = evaluate_scorecard(results, passing_coverage())

    assert not scorecard.full_score
    assert criterion(scorecard, "artifacts").actual == "依赖项未通过"
    assert criterion(scorecard, "entrypoint").actual == "依赖项未通过"
    assert not criterion(scorecard, "artifacts").passed
    assert not criterion(scorecard, "entrypoint").passed


def test_checks_share_project_thresholds_and_requested_repository() -> None:
    checks = {spec.id: spec for spec in build_checks("example/immich-cn")}

    assert f"--cov-fail-under={int(COVERAGE_FLOOR)}" in checks["pytest"].command
    assert "--cov-report=json:build/quality/coverage.json" in checks["pytest"].command
    assert checks["action-pins"].command[-2:] == ("--repository", "example/immich-cn")
    assert checks["artifacts"].depends_on == ("smoke",)
    assert checks["entrypoint"].depends_on == ("smoke",)


def test_load_coverage_returns_none_for_absent_report(tmp_path: Path) -> None:
    assert load_coverage(tmp_path / "missing.json") is None


@pytest.mark.parametrize("payload", ("[]", "{}", '{"totals": []}', '{"totals": {"percent_covered": true}}'))
def test_load_coverage_rejects_malformed_report(tmp_path: Path, payload: str) -> None:
    path = tmp_path / "coverage.json"
    path.write_text(payload, encoding="utf-8")

    with pytest.raises(ValueError):
        load_coverage(path)


@pytest.mark.parametrize("value", ("-0.1", "100.1", "NaN"))
def test_load_coverage_rejects_out_of_range_values(tmp_path: Path, value: str) -> None:
    path = tmp_path / "coverage.json"
    path.write_text(
        f'{{"totals": {{"percent_covered": {value}, "percent_statements_covered": 90, '
        '"percent_branches_covered": 80}}',
        encoding="utf-8",
    )

    with pytest.raises(ValueError):
        load_coverage(path)


def test_scorecard_document_is_serializable_and_preserves_evidence() -> None:
    scorecard = evaluate_scorecard(passing_results(), passing_coverage())
    document = scorecard_document(scorecard, passing_coverage())

    assert document["full_score"] is True
    assert document["score"] == 100.0
    assert document["passed_checks"] == document["total_checks"]
    assert len(document["dimensions"]) == len(DIMENSIONS)
    assert json.loads(json.dumps(document, ensure_ascii=False))["coverage"]["combined"] == 90.0


def test_cli_rejects_directory_without_project_root(tmp_path: Path) -> None:
    assert main(["--repo-root", str(tmp_path)]) == 2
