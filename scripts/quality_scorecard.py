"""计算可用于阻断发布的六维质量评分卡。

评分卡只汇总本次真实执行得到的退出码、覆盖率报告与依赖关系；缺少证据时该项
记为零分并保持未满分，不能通过默认值或历史结果获得通过。
"""

from __future__ import annotations

import argparse
import json
import math
import os
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
EXIT_OK = 0
EXIT_NOT_FULL_SCORE = 1
EXIT_CONFIG_ERROR = 2

COVERAGE_REPORT = Path("build/quality/coverage.json")
COVERAGE_FLOOR = 90.0
STATEMENT_FLOOR = 90.0
BRANCH_FLOOR = 80.0


@dataclass(frozen=True, slots=True)
class Dimension:
    id: str
    label: str


@dataclass(frozen=True, slots=True)
class CheckSpec:
    id: str
    dimension: str
    label: str
    command: tuple[str, ...]
    depends_on: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CommandResult:
    check_id: str
    passed: bool
    exit_code: int | None
    duration_ms: int
    failure: str | None = None


@dataclass(frozen=True, slots=True)
class CoverageMetrics:
    combined: float
    statements: float
    branches: float


@dataclass(frozen=True, slots=True)
class CriterionScore:
    id: str
    dimension: str
    label: str
    passed: bool
    score: float
    actual: str
    target: str


@dataclass(frozen=True, slots=True)
class DimensionScore:
    id: str
    label: str
    passed: bool
    score: float
    criteria: tuple[CriterionScore, ...]


@dataclass(frozen=True, slots=True)
class Scorecard:
    dimensions: tuple[DimensionScore, ...]
    score: float
    full_score: bool

    @property
    def criteria(self) -> tuple[CriterionScore, ...]:
        return tuple(criterion for dimension in self.dimensions for criterion in dimension.criteria)


DIMENSIONS = (
    Dimension("tests", "测试有效性"),
    Dimension("maintainability", "静态质量"),
    Dimension("docs", "文档与契约"),
    Dimension("automation", "自动化与容器边界"),
    Dimension("release", "数据与发布制品"),
    Dimension("supply_chain", "供应链安全"),
)


def build_checks(repository: str) -> tuple[CheckSpec, ...]:
    python = sys.executable
    return (
        CheckSpec(
            "pytest",
            "tests",
            "单元测试与覆盖率报告",
            (
                python,
                "-m",
                "pytest",
                "--cov=immich_cn",
                "--cov-report=term-missing",
                f"--cov-report=json:{COVERAGE_REPORT.as_posix()}",
                f"--cov-fail-under={int(COVERAGE_FLOOR)}",
            ),
        ),
        CheckSpec("lint", "maintainability", "Ruff 静态检查", (python, "-m", "ruff", "check", ".")),
        CheckSpec("format", "maintainability", "Ruff 格式检查", (python, "-m", "ruff", "format", "--check", ".")),
        CheckSpec("typecheck", "maintainability", "mypy 类型检查", (python, "-m", "mypy")),
        CheckSpec(
            "dead-code",
            "maintainability",
            "零引用定义检查",
            (python, "-m", "scripts.check_dead_symbols"),
        ),
        CheckSpec("docs", "docs", "文档与实现契约检查", (python, "scripts/check_docs.py")),
        CheckSpec("workflows", "automation", "工作流契约检查", (python, "scripts/check_workflows.py")),
        CheckSpec("shell", "automation", "Shell 契约检查", (python, "scripts/check_shell.py")),
        CheckSpec(
            "smoke",
            "release",
            "离线合成数据端到端构建",
            (
                python,
                "-m",
                "scripts.smoke_data",
                "--work-dir",
                "build",
                "--dist-dir",
                "dist",
            ),
        ),
        CheckSpec(
            "artifacts",
            "release",
            "发布制品与校验和检查",
            (python, "scripts/check_artifacts.py", "dist"),
            depends_on=("smoke",),
        ),
        CheckSpec(
            "entrypoint",
            "automation",
            "容器入口脚本契约检查",
            ("bash", "scripts/check-entrypoint.sh"),
            depends_on=("smoke",),
        ),
        CheckSpec(
            "action-pins",
            "supply_chain",
            "GitHub Action 固定提交校验",
            (python, "-m", "scripts.check_action_pins", "--repository", repository),
        ),
    )


def _read_percentage(totals: dict[str, Any], key: str) -> float:
    value = totals.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"覆盖率报告缺少数值字段 totals.{key}")
    number = float(value)
    if not math.isfinite(number) or number < 0 or number > 100:
        raise ValueError(f"覆盖率字段 totals.{key} 超出 0..100：{value!r}")
    return number


def load_coverage(path: Path) -> CoverageMetrics | None:
    """读取 coverage.py JSON；文件不存在返回 ``None``，损坏报告直接报错。"""

    if not path.is_file():
        return None
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("覆盖率报告顶层必须是 JSON 对象")
    totals = raw.get("totals")
    if not isinstance(totals, dict):
        raise ValueError("覆盖率报告缺少 totals 对象")
    return CoverageMetrics(
        combined=_read_percentage(totals, "percent_covered"),
        statements=_read_percentage(totals, "percent_statements_covered"),
        branches=_read_percentage(totals, "percent_branches_covered"),
    )


def _emit_failure(output: str, error: str) -> None:
    if error.strip():
        print(error[-4000:], file=sys.stderr)
    if output.strip():
        print(output[-2000:], file=sys.stderr)


def run_command(spec: CheckSpec, repo_root: Path, timeout_seconds: int) -> CommandResult:
    print(f"[RUN] {spec.label}", flush=True)
    started = time.monotonic()
    environment = dict(os.environ)
    environment["PYTHONUTF8"] = "1"
    try:
        completed = subprocess.run(  # noqa: S603
            spec.command,
            cwd=repo_root,
            env=environment,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired:
        duration_ms = round((time.monotonic() - started) * 1000)
        return CommandResult(spec.id, False, None, duration_ms, f"超时（{timeout_seconds} 秒）")
    except OSError as error:
        duration_ms = round((time.monotonic() - started) * 1000)
        return CommandResult(spec.id, False, None, duration_ms, f"无法执行：{error}")

    duration_ms = round((time.monotonic() - started) * 1000)
    passed = completed.returncode == 0
    if not passed:
        _emit_failure(completed.stdout, completed.stderr)
    failure = None if passed else f"退出码 {completed.returncode}"
    return CommandResult(spec.id, passed, completed.returncode, duration_ms, failure)


def _command_passed(
    check_id: str,
    specs: dict[str, CheckSpec],
    results: dict[str, CommandResult],
    seen: frozenset[str] = frozenset(),
) -> bool:
    if check_id in seen:
        return False
    result = results.get(check_id)
    spec = specs.get(check_id)
    if result is None or not result.passed or spec is None:
        return False
    next_seen = seen | {check_id}
    return all(_command_passed(dependency, specs, results, next_seen) for dependency in spec.depends_on)


def _command_criterion(
    spec: CheckSpec, specs: dict[str, CheckSpec], results: dict[str, CommandResult]
) -> CriterionScore:
    result = results.get(spec.id)
    if result is None:
        actual = "未执行"
        score = 0.0
    elif not _command_passed(spec.id, specs, results):
        actual = result.failure or f"退出码 {result.exit_code}" if not result.passed else "依赖项未通过"
        score = 0.0
    else:
        actual = "通过"
        score = 100.0
    return CriterionScore(
        id=spec.id,
        dimension=spec.dimension,
        label=spec.label,
        passed=score == 100.0,
        score=score,
        actual=actual,
        target="通过且依赖通过",
    )


def _coverage_criterion(
    criterion_id: str,
    label: str,
    value: float | None,
    target: float,
    tests_passed: bool,
) -> CriterionScore:
    if value is None:
        actual = "无覆盖率报告"
        score = 0.0
    else:
        actual = f"{value:.2f}%"
        score = max(0.0, min(value / target * 100, 100.0))
    passed = value is not None and tests_passed and value >= target
    return CriterionScore(
        id=criterion_id,
        dimension="tests",
        label=label,
        passed=passed,
        score=score,
        actual=actual,
        target=f"≥ {target:.0f}%",
    )


def evaluate_scorecard(
    results: dict[str, CommandResult],
    coverage: CoverageMetrics | None,
    repository: str = "webees/immich-cn",
) -> Scorecard:
    checks = build_checks(repository)
    specs = {spec.id: spec for spec in checks}
    criteria = [_command_criterion(spec, specs, results) for spec in checks]
    tests_passed = _command_passed("pytest", specs, results)
    criteria.extend(
        (
            _coverage_criterion(
                "tests.coverage",
                "综合覆盖率",
                coverage.combined if coverage is not None else None,
                COVERAGE_FLOOR,
                tests_passed,
            ),
            _coverage_criterion(
                "tests.statements",
                "语句覆盖率",
                coverage.statements if coverage is not None else None,
                STATEMENT_FLOOR,
                tests_passed,
            ),
            _coverage_criterion(
                "tests.branches",
                "分支覆盖率",
                coverage.branches if coverage is not None else None,
                BRANCH_FLOOR,
                tests_passed,
            ),
        )
    )
    by_dimension: dict[str, list[CriterionScore]] = {}
    for criterion in criteria:
        by_dimension.setdefault(criterion.dimension, []).append(criterion)

    dimensions: list[DimensionScore] = []
    for dimension in DIMENSIONS:
        dimension_criteria = tuple(by_dimension.get(dimension.id, ()))
        if not dimension_criteria:
            dimensions.append(DimensionScore(dimension.id, dimension.label, False, 0.0, ()))
            continue
        score = sum(item.score for item in dimension_criteria) / len(dimension_criteria)
        dimensions.append(
            DimensionScore(
                id=dimension.id,
                label=dimension.label,
                passed=all(item.passed for item in dimension_criteria),
                score=score,
                criteria=dimension_criteria,
            )
        )

    score = sum(dimension.score for dimension in dimensions) / len(dimensions)
    full_score = all(dimension.passed for dimension in dimensions)
    return Scorecard(tuple(dimensions), score, full_score)


def scorecard_document(
    scorecard: Scorecard,
    coverage: CoverageMetrics | None,
) -> dict[str, object]:
    criteria = scorecard.criteria
    return {
        "schema_version": SCHEMA_VERSION,
        "objective": "用真实执行证据衡量工程正确性、文档一致性、自动化安全、发布完整性与供应链；任一门禁失败或缺失证据均不得满分。",
        "full_score": scorecard.full_score,
        "score": round(scorecard.score, 2),
        "passed_checks": sum(1 for criterion in criteria if criterion.passed),
        "total_checks": len(criteria),
        "coverage": asdict(coverage) if coverage is not None else None,
        "dimensions": [
            {
                "id": dimension.id,
                "label": dimension.label,
                "passed": dimension.passed,
                "score": round(dimension.score, 2),
                "criteria": [
                    {
                        "id": criterion.id,
                        "label": criterion.label,
                        "passed": criterion.passed,
                        "score": round(criterion.score, 2),
                        "actual": criterion.actual,
                        "target": criterion.target,
                    }
                    for criterion in dimension.criteria
                ],
            }
            for dimension in scorecard.dimensions
        ],
    }


def print_scorecard(scorecard: Scorecard) -> None:
    criteria = scorecard.criteria
    passed = sum(1 for criterion in criteria if criterion.passed)
    state = "满分" if scorecard.full_score else "未满分"
    print(f"质量评分卡：{scorecard.score:.2f}/100（{state}；{passed}/{len(criteria)} 项通过）")
    for dimension in scorecard.dimensions:
        dimension_state = "通过" if dimension.passed else "未通过"
        print(f"- {dimension.label}：{dimension.score:.2f}/100（{dimension_state}）")
    failures = [criterion for criterion in criteria if not criterion.passed]
    for criterion in failures:
        print(f"  未通过项 {criterion.label}：实际 {criterion.actual}；目标 {criterion.target}")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="运行六维质量评分卡；未满分时返回非零退出码")
    parser.add_argument("--repo-root", type=Path, default=Path(), help="仓库根目录")
    parser.add_argument(
        "--repository",
        default=os.environ.get("GITHUB_REPOSITORY", "webees/immich-cn"),
        help="Action pin 校验使用的 GitHub 仓库",
    )
    parser.add_argument(
        "--report",
        type=Path,
        default=Path("build/quality/scorecard.json"),
        help="评分卡 JSON 输出路径",
    )
    parser.add_argument("--timeout", type=int, default=900, help="单个检查的超时秒数")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.timeout <= 0:
        parser.error("--timeout 必须为正整数")

    repo_root = args.repo_root.resolve()
    if not (repo_root / "pyproject.toml").is_file():
        print(f"仓库根目录缺少 pyproject.toml：{repo_root}", file=sys.stderr)
        return EXIT_CONFIG_ERROR

    coverage_path = repo_root / COVERAGE_REPORT
    coverage_path.parent.mkdir(parents=True, exist_ok=True)
    coverage_path.unlink(missing_ok=True)

    checks = build_checks(args.repository)
    specs = {spec.id: spec for spec in checks}
    results: dict[str, CommandResult] = {}
    for spec in checks:
        blocked = [dependency for dependency in spec.depends_on if not _command_passed(dependency, specs, results)]
        if blocked:
            results[spec.id] = CommandResult(
                spec.id,
                False,
                None,
                0,
                f"依赖未通过：{', '.join(blocked)}",
            )
            print(f"[BLOCK] {spec.label}：依赖未通过（{', '.join(blocked)}）")
            continue
        if spec.id == "pytest":
            coverage_path.unlink(missing_ok=True)
        results[spec.id] = run_command(spec, repo_root, args.timeout)

    try:
        coverage = load_coverage(coverage_path)
    except (OSError, ValueError) as error:
        coverage = None
        print(f"覆盖率报告无效：{error}", file=sys.stderr)

    scorecard = evaluate_scorecard(results, coverage, args.repository)
    report_path = args.report if args.report.is_absolute() else repo_root / args.report
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        json.dumps(scorecard_document(scorecard, coverage), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print_scorecard(scorecard)
    print(f"报告：{report_path}")
    return EXIT_OK if scorecard.full_score else EXIT_NOT_FULL_SCORE


if __name__ == "__main__":
    raise SystemExit(main())
