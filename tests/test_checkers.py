"""为仓库自带的四个契约护栏补测试。

这些脚本此前只对"当前仓库状态"运行，没有任何用例验证它们**真的能失败**：
一旦某条规则失效（正则写错、路径变了），CI 依然全绿，保护会静默消失。
这里对每个护栏都构造"合格基线"与"已知坏输入"两组场景。
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import warnings
import zipfile
from pathlib import Path

import pytest
import scripts.check_artifacts as check_artifacts
import scripts.check_workflows as check_workflows

REPO_ROOT = Path(__file__).resolve().parent.parent
#: 护栏运行所需的仓库子集（按脚本实际读取的内容）
REPO_SUBSET = (
    "src",
    "scripts",
    "docker",
    "docs",
    "examples",
    ".github",
    "config",
    "tests",
    "Makefile",
    "pyproject.toml",
    "README.md",
    "CITATION.cff",
    "LICENSE",
    "NOTICE",
    "CONTRIBUTING.md",
    "SECURITY.md",
)


@pytest.fixture
def repo_copy(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    for name in REPO_SUBSET:
        source = REPO_ROOT / name
        target = root / name
        if source.is_dir():
            shutil.copytree(source, target)
        else:
            shutil.copyfile(source, target)
    return root


def run_checker(root: Path, script: str, *args: str) -> subprocess.CompletedProcess[str]:
    """以 ``root`` 为工作目录运行**真实**护栏脚本（``root`` 可以是仓库副本或临时目录）。

    脚本本身取自当前仓库：被测试的是"真实实现 + 被篡改的输入"，
    而不是副本里的脚本，否则测试会随副本一起被改坏。
    """
    env = {**os.environ, "PYTHONPYCACHEPREFIX": str(root / ".pycache-probe")}
    return subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / script), *args],
        cwd=root,
        capture_output=True,
        text=True,
        env=env,
    )


def mutate(path: Path, old: str, new: str) -> None:
    """改写文件并断言改写确实落盘（否则实验无效）。"""
    text = path.read_text(encoding="utf-8")
    assert old in text, f"待替换内容不存在：{path}"
    mutated = text.replace(old, new, 1)
    assert mutated != text
    path.write_text(mutated, encoding="utf-8")
    assert new in path.read_text(encoding="utf-8"), "改写未落盘"


# --------------------------------------------------------------------------
# check_docs.py
# --------------------------------------------------------------------------


def test_check_docs_requires_workflow_documented(repo_copy: Path) -> None:
    """新增工作流必须在文档里被点名，否则用户不知道它存在、也没有失败排查入口。"""
    workflow = repo_copy / ".github" / "workflows" / "secret-automation.yml"
    workflow.write_text("name: Secret\non:\n  schedule:\n    - cron: '0 0 * * *'\n", encoding="utf-8")

    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "secret-automation.yml" in result.stdout


def test_check_docs_passes_on_repo_copy(repo_copy: Path) -> None:
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 0, result.stdout + result.stderr


def test_check_docs_rejects_broken_adr_link(repo_copy: Path) -> None:
    """ADR 也是文档，相对链接失效时必须被机械检查发现。"""
    adr = repo_copy / "docs" / "adr" / "0001-immich-output-contract.md"
    mutate(
        adr,
        "## 背景说明\n",
        "## 背景说明\n\n[缺失文档](missing-adr-target.md)\n",
    )
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "Markdown 链接目标不存在" in result.stdout


def test_check_docs_rejects_dated_evidence_in_adr(repo_copy: Path) -> None:
    """ADR 只豁免「日期」字段，正文里的日期化实测仍必须被拒绝。"""
    adr = repo_copy / "docs" / "adr" / "0001-immich-output-contract.md"
    mutate(
        adr,
        "## 背景说明\n",
        "## 背景说明\n\n2026-10-07实测：某个端点返回了预期结果。\n",
    )
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "日期化历史证据" in result.stdout


def test_check_docs_requires_five_readme_dimensions(repo_copy: Path) -> None:
    """README 维度表重新膨胀为功能清单时必须被报出。"""
    readme = repo_copy / "README.md"
    mutate(
        readme,
        "| 发布方式 | GitHub 发布 + GHCR 多架构镜像 |\n",
        "| 发布方式 | GitHub 发布 + GHCR 多架构镜像 |\n| 更新频率 | 每天自动检查 |\n",
    )
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "维度表必须且只能" in result.stdout


def test_check_docs_rejects_english_only_subheading(repo_copy: Path) -> None:
    """二级以下标题继续使用英文时，文档会重新变成中英混杂。"""
    architecture = repo_copy / "docs" / "architecture.md"
    mutate(architecture, "## 流水线分层", "## Pipeline layers")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "纯英文" in result.stdout


def test_check_docs_rejects_duplicate_readme_doc_index(repo_copy: Path) -> None:
    """README 文档索引重复列出同一篇文档时必须被报出。"""
    readme = repo_copy / "README.md"
    mutate(
        readme,
        "- [架构设计](docs/architecture.md)\n",
        "- [架构设计](docs/architecture.md)\n- [架构设计](docs/architecture.md)\n",
    )
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "重复入口" in result.stdout


def test_check_docs_rejects_broken_markdown_table(repo_copy: Path) -> None:
    """正文插入表格中间后，后续行会失去表头，必须被报出。"""
    development = repo_copy / "docs" / "development.md"
    mutate(
        development,
        "| `--jobs` | CPU 数（最多 8） | 打包并发度 |",
        "说明文字。\n\n| `--jobs` | CPU 数（最多 8） | 打包并发度 |",
    )
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "表格缺少表头或分隔行" in result.stdout


def test_check_docs_rejects_english_prose(repo_copy: Path) -> None:
    """通用英文词重新写回散文时必须被报出，代码标识符不受影响。"""
    readme = repo_copy / "README.md"
    mutate(readme, "创建带 `automation` 标签的议题", "创建带 `automation` 标签的 issue")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "散文使用了应中文化的英文词" in result.stdout


def test_check_docs_covers_release_note_prose(repo_copy: Path) -> None:
    """Release 说明同样会展示给用户，必须纳入散文中文化护栏。"""
    note = repo_copy / ".github" / "auto_release_note.md"
    mutate(note, "本发布由 GitHub Actions", "本 mirror 由 GitHub Actions")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "散文使用了应中文化的英文词" in result.stdout


def test_check_docs_rejects_non_current_state(repo_copy: Path) -> None:
    """文档出现版本沿革或非现行名称时必须被报出。"""
    readme = repo_copy / "README.md"
    mutate(readme, "当前", "旧")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "非当前状态" in result.stdout


def test_check_docs_detects_undocumented_env_var(repo_copy: Path) -> None:
    target = repo_copy / "src" / "immich_cn" / "domain.py"
    mutate(target, "GEO_COLUMNS = 19", 'GEO_COLUMNS = 19\nUNDOCUMENTED = "IMMICH_CN_UNDOCUMENTED_PROBE"')
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "IMMICH_CN_UNDOCUMENTED_PROBE" in result.stdout


def test_check_docs_detects_env_default_drift(repo_copy: Path) -> None:
    """README 配置总览把默认值写错时必须被报出。"""
    readme = repo_copy / "README.md"
    mutate(readme, "| `IMMICH_CN_AMAP_QPS` | `3` |", "| `IMMICH_CN_AMAP_QPS` | `5` |")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "实现为" in result.stdout


def test_check_docs_detects_env_default_source_change(repo_copy: Path) -> None:
    """实现默认值变化但文档未同步时必须被报出。"""
    amap = repo_copy / "src" / "immich_cn" / "providers" / "amap.py"
    mutate(amap, 'positive_int_env("IMMICH_CN_AMAP_QPS", 3)', 'positive_int_env("IMMICH_CN_AMAP_QPS", 9)')
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "IMMICH_CN_AMAP_QPS" in result.stdout


def test_check_docs_detects_duplicate_env_default_drift(repo_copy: Path) -> None:
    """同一变量在两张配置表各写一份时，默认值不一致必须被报出。"""
    readme = repo_copy / "README.md"
    mutate(
        readme,
        "| `IMMICH_CN_PATTERN` | `{admin_2}` | 释放时的展示粒度",
        "| `IMMICH_CN_PATTERN` | `{admin_3}` | 释放时的展示粒度",
    )
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "默认值前后不一致" in result.stdout


def test_check_docs_detects_cli_flag_drift(repo_copy: Path) -> None:
    readme = repo_copy / "README.md"
    mutate(readme, "## 快速开始", "`immich-cn all --definitely-not-a-flag`\n\n## 快速开始")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "--definitely-not-a-flag" in result.stdout


def test_check_docs_requires_matching_coverage_gate(repo_copy: Path) -> None:
    """本地 make test 与 CI 的覆盖率下限必须一致，否则本地全绿不代表 CI 会绿。"""
    makefile = repo_copy / "Makefile"
    mutate(
        makefile,
        "--cov-report=term-missing --cov-fail-under=90",
        "--cov-report=term-missing",
    )
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "make check 会弱于质量评分卡" in result.stdout


def test_check_docs_requires_scorecard_coverage_floor(repo_copy: Path) -> None:
    """统一评分卡与 Makefile 的覆盖率下限不一致时必须报警。"""
    scorecard = repo_copy / "scripts" / "quality_scorecard.py"
    mutate(scorecard, "COVERAGE_FLOOR = 90.0", "COVERAGE_FLOOR = 80.0")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "覆盖率门禁不一致" in result.stdout


def test_check_docs_requires_duplicate_scorecard_coverage_floor(repo_copy: Path) -> None:
    """后置阈值覆盖不能借前置声明骗过文档契约检查。"""
    scorecard = repo_copy / "scripts" / "quality_scorecard.py"
    mutate(
        scorecard,
        "BRANCH_FLOOR = 80.0",
        "BRANCH_FLOOR = 80.0\nCOVERAGE_FLOOR = 10.0",
    )
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "定义了多个 COVERAGE_FLOOR" in result.stdout


def test_check_docs_requires_ci_quality_scorecard(repo_copy: Path) -> None:
    """CI 绕过统一质量评分卡时，其它单点门禁全绿也不能算完整通过。"""
    ci = repo_copy / ".github" / "workflows" / "ci.yml"
    mutate(
        ci,
        "python scripts/quality_scorecard.py",
        "echo python scripts/quality_scorecard.py",
    )
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "未运行统一质量评分卡" in result.stdout


def test_check_docs_detects_undocumented_cli_flag(repo_copy: Path) -> None:
    """反向检查：实现里存在的 CLI 参数在文档中消失时必须报警。"""
    development = repo_copy / "docs" / "development.md"
    mutate(
        development,
        "| `--min-cn-ratio` | `0.90` | 仅 `verify`：中国记录的中文名称覆盖率下限 |\n",
        "",
    )
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "文档未记录的 CLI 参数" in result.stdout
    assert "--min-cn-ratio" in result.stdout


def test_check_docs_detects_missing_notice_reference(repo_copy: Path) -> None:
    readme = repo_copy / "README.md"
    licensing = repo_copy / "docs" / "licensing.md"
    mutate(readme, "[NOTICE](NOTICE)", "NOTICE")
    mutate(licensing, "[NOTICE](../NOTICE)", "NOTICE")
    # 两处链接都被移除后，NOTICE 只在正文里作为普通词出现，不应再被算作引用
    for path in (readme, licensing):
        text = path.read_text(encoding="utf-8").replace("NOTICE", "许可说明")
        path.write_text(text, encoding="utf-8")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "NOTICE" in result.stdout


def test_check_docs_requires_every_default_pattern_in_readme(repo_copy: Path) -> None:
    """默认发布的每种 pattern 都要在 README 表里有入口，否则制品存在但用户找不到。"""
    readme = repo_copy / "README.md"
    mutate(readme, "| `{admin_3} {admin_4}` | 昆山市 周市镇 |\n", "")

    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "{admin_3} {admin_4}" in result.stdout


def test_check_docs_detects_numeric_drift(repo_copy: Path) -> None:
    readme = repo_copy / "README.md"
    mutate(readme, "共 14 个地理数据变体", "共 13 个地理数据变体")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "13 个 geodata 变体" in result.stdout


def test_check_docs_detects_makefile_download_size_drift(repo_copy: Path) -> None:
    makefile = repo_copy / "Makefile"
    mutate(makefile, "首次下载约 260 MiB 压缩数据", "首次下载约 1.5 GiB 压缩数据")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "首次下载体积" in result.stdout or "压缩下载约 260 MiB" in result.stdout


def test_check_docs_requires_complete_make_check_description(repo_copy: Path) -> None:
    """make check 的说明不能漏掉 docs/workflows/shellcheck 门禁。"""
    contributing = repo_copy / "CONTRIBUTING.md"
    mutate(
        contributing,
        "make check       # lint + typecheck + test + docs + workflows + shellcheck",
        "make check       # lint + mypy + pytest",
    )
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "实际门禁" in result.stdout


def test_check_docs_detects_wrong_image_dataset_claim(repo_copy: Path) -> None:
    faq = repo_copy / "docs" / "operations.md"
    mutate(
        faq,
        "镜像内置的是默认非完整数据集",
        "镜像内置的是完整数据集（点位更多）\n\n镜像内置的是默认非完整数据集",
    )
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "不能声称内置 full 数据集" in result.stdout


def test_check_docs_detects_stale_plain_patterns_table_claim(repo_copy: Path) -> None:
    development = repo_copy / "docs" / "development.md"
    mutate(
        development,
        "明文变体表 `immich-cn-patterns-v1.tsv` 默认不会生成",
        "明文变体表 `immich-cn-patterns-v1.tsv` 默认在打包完成后删除",
    )
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "不生成明文 immich-cn-patterns-v1.tsv" in result.stdout


def test_check_docs_detects_missing_referenced_path(repo_copy: Path) -> None:
    """文档引用的仓库文件写错路径（例如漏掉 src/ 前缀）必须被报出。"""
    contributing = repo_copy / "CONTRIBUTING.md"
    mutate(
        contributing,
        "`src/immich_cn/providers/__init__.py:build_chain`",
        "`providers/__init__.py:build_chain`",
    )
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "引用了不存在的文件" in result.stdout


def test_check_docs_detects_undocumented_source(repo_copy: Path) -> None:
    """新增上游数据源但未同步 docs/data-sources.md 时必须被报出。"""
    settings = repo_copy / "src" / "immich_cn" / "settings.py"
    mutate(
        settings,
        '        SourceSpec(\n            name="alternateNamesV2",',
        "        SourceSpec(\n"
        '            name="probeUndocumentedSource",\n'
        '            url=f"{GEONAMES_BASE}/probe.txt",\n'
        '            filename="probe.txt",\n'
        "        ),\n"
        '        SourceSpec(\n            name="alternateNamesV2",',
    )
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "未在 docs/data-sources.md 记录" in result.stdout


def test_check_docs_detects_stale_module_name(repo_copy: Path) -> None:
    """命名规范表里的模块名在源码中不存在时必须被报出。"""
    naming = repo_copy / "docs" / "conventions.md"
    mutate(
        naming,
        "| `artifact_spec.py` | 制品命名规范与解析 |",
        "| `artifact_spec_v2.py` | 制品命名规范与解析 |",
    )
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "模块名" in result.stdout


def test_check_docs_detects_broken_markdown_link(repo_copy: Path) -> None:
    """Markdown 相对链接指向不存在的文件时必须被报出。"""
    readme = repo_copy / "README.md"
    mutate(readme, "- [许可署名](docs/licensing.md)", "- [许可署名](docs/licensing-x.md)")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "Markdown 链接目标不存在" in result.stdout


def test_check_docs_detects_manifest_field_drift(repo_copy: Path) -> None:
    """manifest 顶层字段名在文档里写错时必须被报出。"""
    spec = repo_copy / "docs" / "data-format.md"
    mutate(spec, "| `patternsTable` |", "| `patternTableX` |")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "未记录清单顶层字段" in result.stdout


def test_check_docs_detects_new_manifest_field(repo_copy: Path) -> None:
    """实现新增 manifest 顶层字段但文档未记录时必须被报出。"""
    packaging = repo_copy / "src" / "immich_cn" / "packaging.py"
    mutate(
        packaging,
        'manifest["patternsTable"] = PATTERNS_FILE',
        'manifest["probeNewField"] = "x"\n    manifest["patternsTable"] = PATTERNS_FILE',
    )
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "probeNewField" in result.stdout


def test_check_docs_requires_manifest_stats_scope(repo_copy: Path) -> None:
    """stats 是规范层 full 口径，缺少口径说明时必须被报出。"""
    spec = repo_copy / "docs" / "data-format.md"
    mutate(spec, "`sourcePlaces + extraPlaces == outputPlaces`；", "记录数之间的关系见实现；")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "未说明 stats 口径" in result.stdout


def test_check_docs_requires_admin_entries_scope(repo_copy: Path) -> None:
    """adminEntries 与 admin_areas 口径不同，文档缺少边界时必须被报出。"""
    spec = repo_copy / "docs" / "data-format.md"
    mutate(spec, "不等于规范 SQLite 的 `admin_areas` 行数", "是行政层级条目数")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "未说明 adminEntries" in result.stdout


def test_check_docs_requires_drop_split_documentation(repo_copy: Path) -> None:
    """丢弃计数必须分段说明，否则合并后的数字会被误读为单一阶段的丢弃量。"""
    spec = repo_copy / "docs" / "data-format.md"
    mutate(spec, "`droppedPlaces = droppedCities + droppedExtra`：", "丢弃计数说明：")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "未说明 stats 口径" in result.stdout
    assert "droppedExtra" in result.stdout


def test_check_docs_detects_cjk_soft_break(repo_copy: Path) -> None:
    """中文段落被折行后，Markdown 会在渲染时插入空格，必须被拦下。"""
    readme = repo_copy / "README.md"
    mutate(
        readme,
        "本项目按独立实现组织：代码、配置、工作流与数据构建脚本由本项目维护",
        "本项目按独立实现组织：代码、配置、工作流与数据构建脚本\n由本项目维护",
    )
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "中文软换行" in result.stdout


def test_check_docs_detects_quote_soft_break(repo_copy: Path) -> None:
    """引用块内的软换行同样会插入空格。"""
    licensing = repo_copy / "docs" / "licensing.md"
    mutate(
        licensing,
        "属公有领域。数据处理由 immich-cn",
        "属公有领域。\n> 数据处理由 immich-cn",
    )
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "引用块内的中文软换行" in result.stdout


def test_check_docs_detects_citation_punct_space(repo_copy: Path) -> None:
    """CITATION.cff 折叠标量会在中文标点后留下空格，必须被拦下。"""
    citation = repo_copy / "CITATION.cff"
    mutate(
        citation,
        "为 Immich 提供中国本地化的反向地理编码地理数据：核心",
        ("为 Immich 提供中国本地化的反向地理编码地理数据： 核心"),
    )
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "中文标点后出现空格" in result.stdout


def test_check_docs_detects_missing_hk_district(repo_copy: Path) -> None:
    """hk_districts 少一个区，该区地名就会丢掉「香港岛/九龙/新界」前缀。"""
    overrides = repo_copy / "config" / "overrides.toml"
    mutate(overrides, '"沙田区" = "新界"\n', "")
    # 生效表是「代码默认表 + 文件覆盖」的合并结果，因此两处都要移除才算真正缺失
    local = repo_copy / "src" / "immich_cn" / "localization.py"
    mutate(local, '    "沙田区": "新界",\n', "")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "沙田区" in result.stdout
    assert "香港区议会分区" in result.stdout


def test_check_docs_detects_wrong_hk_district_region(repo_copy: Path) -> None:
    """区域归属写错（例如把沙田划到九龙）同样要报错。"""
    overrides = repo_copy / "config" / "overrides.toml"
    mutate(overrides, '"沙田区" = "新界"', '"沙田区" = "九龙"')
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "区域归属与官方划分不符" in result.stdout


def test_check_docs_detects_language_priority_drift(repo_copy: Path) -> None:
    """文档里的中文语言优先级链必须与 LANGUAGE_PRIORITY 同序。"""
    doc = repo_copy / "docs" / "data-sources.md"
    mutate(doc, "zh-Hans > zh-CN >", "zh-CN > zh-Hans >")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "中文语言优先级与实现不一致" in result.stdout


def test_check_docs_rejects_stale_geodata_import_wording(repo_copy: Path) -> None:
    """上游是「相等则跳过」，写成「按新旧比较」必须被拦下。"""
    faq = repo_copy / "docs" / "operations.md"
    mutate(
        faq,
        "Immich 只在 `geodata-date.txt` 与上次导入记录的值**不同**时才重新导入",
        "Immich 只在 `geodata-date.txt` 比上次导入时间更新时才重新导入",
    )
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "不准确的导入条件" in result.stdout


def test_check_docs_rejects_stale_geodata_import_wording_in_container_script(repo_copy: Path) -> None:
    """容器入口注释同样会指导维护者，不能绕过上游导入条件护栏。"""
    entrypoint = repo_copy / "docker" / "entrypoint.sh"
    mutate(
        entrypoint,
        "# Immich 只在 geodata-date.txt 与上次记录相等时跳过导入，这里给出显式刷新开关。",
        "# Immich 只在 geodata-date.txt 比上次导入更新时才重新导入，这里给出显式开关。",
    )
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "不准确的导入条件" in result.stdout


def test_check_docs_requires_explicit_immich_column_indexing(repo_copy: Path) -> None:
    """“第 1 列”在 0-based split 中会产生歧义，必须明确标注索引口径。"""
    architecture = repo_copy / "docs" / "architecture.md"
    mutate(
        architecture,
        "第 1 列（0 基）是展示名",
        "第 1 列是展示名",
    )
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "0 基" in result.stdout


def test_check_docs_rejects_ui_translation_as_upstream_requirement(repo_copy: Path) -> None:
    """Immich 已有 zh_Hans/zh_Hant，不能把 UI translation 写成需要上游修改。"""
    integration = repo_copy / "docs" / "immich-integration.md"
    mutate(
        integration,
        "| 必须由上游修改 | 不在本项目做不安全补丁或界面复刻 | 全局界面时区、任意地图瓦片 |",
        "| 必须由上游修改 | 不在本项目做不安全补丁或界面复刻 | 全局界面时区、任意地图瓦片、界面翻译 |",
    )
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "界面翻译" in result.stdout


def test_check_docs_requires_current_release_locale_boundary(repo_copy: Path) -> None:
    """文档不能只写 v3.3.0，而丢掉仍受支持的 v3.2.4 locale 边界。"""
    integration = repo_copy / "docs" / "immich-integration.md"
    mutate(
        integration,
        "Immich v3.2.4 与 v3.3.0 都已内置",
        "Immich v3.3.0 已内置",
    )
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "v3.2.4" in result.stdout


def test_check_docs_requires_nginx_upload_buffering_contract(repo_copy: Path) -> None:
    """Nginx 示例漏掉上传旁路缓冲时，Immich 大文件会先被代理层落盘。"""
    nginx = repo_copy / "examples" / "nginx" / "immich-cn.conf"
    mutate(
        nginx,
        "    proxy_request_buffering off;\n",
        "",
    )
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "proxy_request_buffering off" in result.stdout


def test_check_docs_rejects_long_cache_on_nginx_errors(repo_copy: Path) -> None:
    """Cache-Control always 会把 404/500 也标成一年公共缓存。"""
    nginx = repo_copy / "examples" / "nginx" / "immich-cn.conf"
    mutate(
        nginx,
        'add_header Cache-Control "public, max-age=31536000, immutable";',
        'add_header Cache-Control "public, max-age=31536000, immutable" always;',
    )
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "错误响应" in result.stdout


def test_check_docs_rejects_stale_immich_upload_path(repo_copy: Path) -> None:
    """Immich v3.3 媒体目录是 /data，旧示例不能继续挂载到 /usr/src/app/upload。"""
    compose = repo_copy / "examples" / "compose.server.yml"
    mutate(
        compose,
        "${UPLOAD_LOCATION}:/data",
        "${UPLOAD_LOCATION}:/usr/src/app/upload",
    )
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "/data" in result.stdout


def test_check_docs_requires_machine_learning_in_full_compose(repo_copy: Path) -> None:
    """完整 Compose 示例缺少 machine-learning 时功能会不完整。"""
    compose = repo_copy / "examples" / "compose.acceleration.yml"
    mutate(
        compose,
        "  immich-machine-learning:\n",
        "  immich-machine-learning-disabled:\n",
    )
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "immich-machine-learning" in result.stdout


def test_check_docs_requires_current_release_valkey_digest(repo_copy: Path) -> None:
    """Compose 应使用 Immich v3.3 官方示例对齐的 Valkey digest。"""
    compose = repo_copy / "examples" / "compose.server.yml"
    mutate(
        compose,
        "sha256:70739f85ad2ee01a726a965584a0f94895f01b0c60b3cc8b0aeef11eaa6888cf",
        "sha256:c123e3715db63d06d4ad6964884037aa0d5d4d703939b9929954112889708e1d",
    )
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "Valkey" in result.stdout


def test_check_docs_rejects_stale_timezone_api_description(repo_copy: Path) -> None:
    """timezone 文档不能把 PUT 写成无条件批量更新方法。"""
    timezone = repo_copy / "docs" / "timezone.md"
    mutate(
        timezone,
        "并优先通过 `PATCH /api/assets` 批量更新；仅在返回 `404`/`405` 时才回退到 `PUT /api/assets`",
        "并通过 `PUT /api/assets` 批量更新",
    )
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "PUT" in result.stdout


def test_check_docs_detects_license_field_drift(repo_copy: Path) -> None:
    """pyproject 的 license 与 LICENSE/CITATION 不一致时必须报错。"""
    pyproject = repo_copy / "pyproject.toml"
    mutate(pyproject, 'license = "MIT"', 'license = "Apache-2.0"')
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "许可声明不一致" in result.stdout
    assert "pyproject.toml 的 license" in result.stdout


def test_check_docs_detects_missing_data_license_exception(repo_copy: Path) -> None:
    """NOTICE 丢掉「数据制品不属于 MIT」的例外说明时必须报错。"""
    notice = repo_copy / "NOTICE"
    mutate(notice, "并不属于 MIT 许可范围", "属于 MIT 许可范围")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "数据制品不适用纯 MIT" in result.stdout


def test_check_docs_detects_version_drift(repo_copy: Path) -> None:
    """pyproject / __init__ / CITATION 三处版本号必须一致。"""
    citation = repo_copy / "CITATION.cff"
    mutate(citation, "version: 3.3.0.1", "version: 3.3.0.2")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "版本号不一致" in result.stdout


def test_check_docs_detects_package_version_drift(repo_copy: Path) -> None:
    """包的 __version__ 与 pyproject 漂移时同样要报错（镜像 OCI version 取自前者）。"""
    init = repo_copy / "src" / "immich_cn" / "__init__.py"
    mutate(init, '__version__ = "3.3.0.1"', '__version__ = "3.3.0.0"')
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "版本号不一致" in result.stdout


def test_check_docs_requires_four_part_project_version(repo_copy: Path) -> None:
    """项目版本必须与 Immich 对齐为四段式，而不是三段式。"""
    init = repo_copy / "src" / "immich_cn" / "__init__.py"
    mutate(init, '__version__ = "3.3.0.1"', '__version__ = "3.3.0"')
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "四段式" in result.stdout


def test_check_docs_requires_both_langs_paths_in_install_readme(repo_copy: Path) -> None:
    """数据镜像落地的 README 必须同时给出两个 Immich 版本区间的挂载路径。

    2026-10-07 实测：已发布镜像里的 README 只写了 `Immich < 1.136`，1.136.0 ~ 3.2.x
    的用户会照它把覆盖包放到 `/usr/src/app/node_modules/`（错误位置）。
    """
    install = repo_copy / "docker" / "install.sh"
    mutate(
        install,
        "                          Immich 1.136.0 ~ 3.2.x  -> /usr/src/app/server/node_modules/i18n-iso-countries\n",
        "",
    )

    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "server/node_modules" in result.stdout


def test_check_docs_requires_i18n_asset_for_release_users(repo_copy: Path) -> None:
    """geodata zip 不含 langs/，让用户挂载它就必须同时说明要下载 i18n 覆盖包。"""
    deployment = repo_copy / "docs" / "deployment.md"
    mutate(
        deployment,
        "`immich-cn-i18n-json-v1.zip`",
        "国家名称覆盖包",
    )

    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "immich-cn-i18n-json-v1.zip" in result.stdout


def test_check_docs_rejects_misleading_adm4_wording(repo_copy: Path) -> None:
    """把 73 条说成 GeoNames 的 ADM4 总数会被严重误读，必须拦下。"""
    readme = repo_copy / "README.md"
    mutate(
        readme,
        "ADM4` 记录及其 `admin4` 代码；",
        "ADM4` 记录及其 `admin4` 代码；因为 GeoNames 几乎没有乡镇级 `ADM4` 记录；",
    )
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "会被误读的 ADM4 表述" in result.stdout


def test_check_docs_requires_adm4_code_explanation(repo_copy: Path) -> None:
    """四级回退必须说明取决于 admin3/admin4 代码，而不是写死计数。"""
    readme = repo_copy / "README.md"
    data_sources = repo_copy / "docs" / "data-sources.md"
    china = repo_copy / "docs" / "china.md"
    mutate(readme, "`ADM4` 记录及其 `admin4` 代码", "`ADM4` 记录")
    mutate(data_sources, "当前记录中的行政代码与匹配策略", "匹配策略")
    mutate(china, "当前记录中的行政代码与匹配策略", "匹配策略")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "没有文档说明 ADM4 的代码覆盖与回退边界" in result.stdout


def test_check_docs_rejects_stale_immich_countryinfo_boundary(repo_copy: Path) -> None:
    """Immich 的分界点是 3.3.0：写回 3.0 必须被拦下（上游 v3.0.0~v3.2.4 仍用 i18n-iso-countries）。"""
    readme = repo_copy / "README.md"
    mutate(readme, "3.3.0 起改读 countryInfo.txt", "3.0 起改读 countryInfo.txt")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "过时的 Immich 版本分界" in result.stdout


def test_check_docs_rejects_missing_countryinfo_boundary(repo_copy: Path) -> None:
    """提到 countryInfo.txt 却不写版本分界时同样要报错。"""
    readme = repo_copy / "README.md"
    mutate(readme, "（3.3.0 起改读 countryInfo.txt）", "（改读 countryInfo.txt）")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "未写明分界" in result.stdout or "没有任何文档声明" in result.stdout


def test_check_docs_detects_dataset_member_drift(repo_copy: Path) -> None:
    """归档成员名写成构建期中间文件名（dataset.sqlite）时必须报错。"""
    spec = repo_copy / "docs" / "data-format.md"
    mutate(spec, "| `immich-cn-dataset-v1.sqlite` |", "| `dataset.sqlite` |")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "数据集归档成员" in result.stdout


def test_check_docs_detects_sqlite_example_member_drift(repo_copy: Path) -> None:
    """sqlite3 示例必须使用归档内的真实成员名。"""
    spec = repo_copy / "docs" / "data-format.md"
    mutate(spec, "sqlite3 immich-cn-dataset-v1.sqlite \\", "sqlite3 dataset.sqlite \\")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "sqlite3 示例" in result.stdout


def test_check_docs_covers_release_notes_and_issue_template(repo_copy: Path) -> None:
    """Release 说明与 Issue 模板同样会被渲染，必须纳入资产名与换行护栏。"""
    note = repo_copy / ".github" / "auto_release_note.md"
    mutate(note, "`immich-cn-geodata-admin2-default-v1.zip`", "`immich-cn-geodata-immich-admin2-default-v1.zip`")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "重复项目命名空间" in result.stdout


def test_check_docs_covers_issue_template_soft_break(repo_copy: Path) -> None:
    """Issue 模板里的中文软换行会被渲染成空格，必须被拦下。"""
    template = repo_copy / ".github" / "ISSUE_TEMPLATE" / "bug_report.yml"
    mutate(
        template,
        "固有限制：可以尝试 `immich-cn-geodata-admin2-full-v1.zip`，或到",
        "固有限制：可以尝试 `immich-cn-geodata-admin2-full-v1.zip`，\n        > 或到",
    )
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "中文软换行" in result.stdout


def test_check_docs_rejects_rewrite_positioning(repo_copy: Path) -> None:
    readme = repo_copy / "README.md"
    mutate(readme, "本项目按独立实现组织", "本项目是独立重写版本")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "错误的项目定位" in result.stdout


def test_check_docs_requires_china_localization_anchor(repo_copy: Path) -> None:
    """README 丢掉 canonical positioning 时必须失败，避免范围再次漂移。"""
    readme = repo_copy / "README.md"
    mutate(readme, "immich-cn 为 Immich 提供中国本地化的反向地理编码地理数据", "Immich 数据工具")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "中国本地化定位锚点" in result.stdout


def test_check_docs_requires_china_localization_areas(repo_copy: Path) -> None:
    """core/optional scope 表被删掉一项时必须失败，避免范围描述被弱化。"""
    localization = repo_copy / "docs" / "china.md"
    mutate(localization, "| 检索 |", "| 查询 |")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "缺少「检索」行" in result.stdout


def test_check_docs_rejects_china_localization_roadmap(repo_copy: Path) -> None:
    """专题文档只记录当前状态；重新引入 roadmap / 进展类内容必须失败。"""
    localization = repo_copy / "docs" / "china.md"
    mutate(localization, "## 加速边界", "## 演进路线\n\n- **阶段 4（待办）**：行政区划补全。\n\n## 加速边界")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "roadmap" in result.stdout


def test_check_docs_requires_project_scope_sections(repo_copy: Path) -> None:
    """canonical scope 必须显式区分 core、optional 和 non-goals。"""
    scope = repo_copy / "docs" / "china.md"
    mutate(scope, "## 可选支持", "## 其他")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "可选支持" in result.stdout


def test_check_docs_rejects_deprecated_scope_phrases(repo_copy: Path) -> None:
    """已废弃的泛化定位不能重新写回 README。"""
    readme = repo_copy / "README.md"
    mutate(readme, "## 快速开始", "本地化不止于翻译：六个层面。\n\n## 快速开始")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "已废弃的范围表述" in result.stdout


def test_check_docs_requires_china_timezone(repo_copy: Path) -> None:
    """面向中国用户的部署示例必须显式设置中国时区。"""
    compose = repo_copy / "examples" / "compose.server.yml"
    mutate(compose, "      TZ: Asia/Shanghai\n", "")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "中国本地化默认时区" in result.stdout


def test_check_docs_requires_china_acceleration_entrypoint(repo_copy: Path) -> None:
    """README 必须把 CDN 与静态资源加速列为中国本地化的一等能力。"""
    readme = repo_copy / "README.md"
    text = readme.read_text(encoding="utf-8")
    assert "docs/china.md" in text
    readme.write_text(text.replace("docs/china.md", "docs/other.md"), encoding="utf-8")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "docs/china.md" in result.stdout


def test_check_docs_requires_acceleration_cache_boundary(repo_copy: Path) -> None:
    """加速文档必须明确不可变静态资源与 API 的缓存边界。"""
    acceleration = repo_copy / "docs" / "china.md"
    text = acceleration.read_text(encoding="utf-8")
    assert "/_app/immutable/" in text
    acceleration.write_text(text.replace("/_app/immutable/", "/assets/"), encoding="utf-8")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "/_app/immutable/" in result.stdout


def test_check_docs_requires_acceleration_examples(repo_copy: Path) -> None:
    """加速文档必须引用可直接部署的 compose 与 Nginx 示例。"""
    acceleration = repo_copy / "docs" / "china.md"
    mutate(acceleration, "../examples/compose.acceleration.yml", "../examples/compose.server.yml")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "../examples/compose.acceleration.yml" in result.stdout


def test_check_docs_requires_jsdelivr_release_limit(repo_copy: Path) -> None:
    """免费 CDN 说明必须保留 Release 附件不能被 jsDelivr 直接代理的边界。"""
    acceleration = repo_copy / "docs" / "china.md"
    mutate(acceleration, "不能代理 GitHub 发布资产", "不能代理 GitHub 发布文件")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "发布资产" in result.stdout


def test_check_docs_requires_china_jsdelivr_default(repo_copy: Path) -> None:
    """加速文档必须保留中国默认节点和用户可配置入口。"""
    acceleration = repo_copy / "docs" / "china.md"
    text = acceleration.read_text(encoding="utf-8")
    assert "cdn.jsdmirror.com" in text
    acceleration.write_text(text.replace("cdn.jsdmirror.com", "cdn.jsdelivr.net"), encoding="utf-8")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "cdn.jsdmirror.com" in result.stdout


def test_check_docs_requires_english_data_update_badge(repo_copy: Path) -> None:
    """GitHub badge alt text 过长会溢出，必须使用英文短标签。"""
    readme = repo_copy / "README.md"
    mutate(readme, "[![Data Update]", "[![全自动更新数据]")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "badge" in result.stdout


def test_check_docs_requires_ghcr_mirror_default(repo_copy: Path) -> None:
    """中国部署文档必须默认使用可达 GHCR mirror。"""
    readme = repo_copy / "README.md"
    text = readme.read_text(encoding="utf-8")
    assert "ghcr.nju.edu.cn" in text
    readme.write_text(text.replace("ghcr.nju.edu.cn", "ghcr.io"), encoding="utf-8")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "ghcr.nju.edu.cn" in result.stdout


def test_check_docs_requires_ghcr_mirror_override(repo_copy: Path) -> None:
    """Compose 示例必须允许用户切换到官方或其他 mirror。"""
    compose = repo_copy / "examples" / "compose.server.yml"
    text = compose.read_text(encoding="utf-8")
    assert "IMMICH_CN_GHCR_MIRROR" in text
    compose.write_text(text.replace("IMMICH_CN_GHCR_MIRROR", "REMOVED_GHCR_MIRROR"), encoding="utf-8")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "IMMICH_CN_GHCR_MIRROR" in result.stdout


def test_check_docs_requires_canonical_container_url(repo_copy: Path) -> None:
    """pyproject 的 Container Image 必须指向真实存在的仓库包页面。"""
    pyproject = repo_copy / "pyproject.toml"
    mutate(
        pyproject,
        'https://github.com/webees/immich-cn/pkgs/container/immich-cn"',
        'https://github.com/webees/immich-cn/pkgs/container/immich-cn%2Fgeodata"',
    )
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "Container Image" in result.stdout


def test_check_docs_requires_accurate_security_api_transport(repo_copy: Path) -> None:
    """脚本使用 urllib 时，安全策略不能只写 gh。"""
    security = repo_copy / "SECURITY.md"
    text = security.read_text(encoding="utf-8")
    security.write_text(text.replace("urllib", "HTTP 客户端"), encoding="utf-8")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "urllib" in result.stdout


def test_check_docs_requires_immich_integration_contract(repo_copy: Path) -> None:
    """Immich 上游依赖和不可修改边界必须有契约文档。"""
    doc = repo_copy / "docs" / "immich-integration.md"
    mutate(doc, "必须由上游修改", "其他改动")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "必须由上游修改" in result.stdout


def test_check_docs_requires_immich_import_filter(repo_copy: Path) -> None:
    """漏记 PPLX/PPLH 过滤会让读者把制品行数当成 Immich 实际导入行数。"""
    doc = repo_copy / "docs" / "immich-integration.md"
    text = doc.read_text(encoding="utf-8")
    assert "PPLX" in text
    doc.write_text(text.replace("PPLX", "PPL"), encoding="utf-8")

    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "PPLX" in result.stdout


def test_check_docs_requires_technical_terminology(repo_copy: Path) -> None:
    """术语规范必须保留英文核心技术术语，防止文档重新退化为一味中文化。"""
    terminology = repo_copy / "docs" / "conventions.md"
    mutate(terminology, "| `artifact` |", "| `制品` |")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "artifact" in result.stdout


def test_check_docs_rejects_process_claims(repo_copy: Path) -> None:
    """历史过程断言（例如“未从同类项目移植”）无法由当前树验证，必须被拒绝。"""
    readme = repo_copy / "README.md"
    mutate(readme, "本项目按独立实现组织", "本项目按独立实现组织，也未从同类项目移植实现")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "不可验证或越界声明" in result.stdout


def test_check_docs_rejects_dated_evidence(repo_copy: Path) -> None:
    """文档只记录当前契约；日期化的实测结论会过期并变成维护垃圾。"""
    readme = repo_copy / "README.md"
    mutate(readme, "## 快速开始", "2026-10-07实测：某个镜像源返回了预期结果。\n\n## 快速开始")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "日期化历史证据" in result.stdout


def test_check_docs_rejects_legal_conclusions(repo_copy: Path) -> None:
    """工程文档不能对法律状态下结论，例如“不构成格式继承”。"""
    licensing = repo_copy / "docs" / "licensing.md"
    mutate(licensing, "本项目按独立实现组织", "本项目按独立实现组织，不构成任何格式继承")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "不可验证或越界声明" in result.stdout


def test_check_docs_requires_independence_guidance(repo_copy: Path) -> None:
    """独立性声明必须指向可核查的范围与边界，否则读者无法判断声明依据。"""
    readme = repo_copy / "README.md"
    mutate(
        readme,
        "核查范围、关键词与边界见 [规范与约定](docs/conventions.md)。",
        "核查范围、关键词与边界见项目维护记录。",
    )
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "核查范围与边界" in result.stdout


def test_check_docs_rejects_sla_promise(repo_copy: Path) -> None:
    """响应时间无法保证，必须写成“通常”并注明不是服务水平承诺。"""
    security = repo_copy / "SECURITY.md"
    mutate(security, "我们通常会在 7 天内给出初步回复", "我们会在 7 天内给出初步回复")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "时间承诺" in result.stdout


def test_check_docs_requires_upstream_acknowledgement_at_bottom(repo_copy: Path) -> None:
    readme = repo_copy / "README.md"
    link = (
        "- [ZingLix/immich-geodata-cn](https://github.com/ZingLix/immich-geodata-cn)："
        "早期中文 Immich 地理数据思路提供了启发；本项目独立实现，"
        "当前树未引用或打包该项目的代码与人工整理数据。"
    )
    mutated = readme.read_text(encoding="utf-8").replace(link, "")
    mutated = mutated.replace("## 数据模型与使用方式", f"{link}\n\n## 数据模型与使用方式")
    readme.write_text(mutated, encoding="utf-8")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "底部致谢" in result.stdout


def test_check_docs_rejects_duplicate_independence_anchor(repo_copy: Path) -> None:
    """独立性声明重复出现时必须失败，正文只应在 conventions 写一次。"""
    readme = repo_copy / "README.md"
    mutate(
        readme,
        "\n\n## 自动更新",
        "\n本项目按独立实现组织，另写一段重复声明。\n\n## 自动更新",
    )
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "独立性声明出现" in result.stdout


def test_check_docs_rejects_absolute_claims(repo_copy: Path) -> None:
    readme = repo_copy / "README.md"
    mutate(readme, "本项目按独立实现组织", "本项目是完全独立的实现")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "绝对化表述" in result.stdout


def test_check_docs_rejects_legacy_asset_names(repo_copy: Path) -> None:
    readme = repo_copy / "README.md"
    mutate(readme, "## 快速开始", "`immich-cn-geodata-immich-admin2-default-v1.zip`\n\n## 快速开始")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "重复项目命名空间" in result.stdout


def test_check_docs_rejects_unregistered_asset_names(repo_copy: Path) -> None:
    readme = repo_copy / "README.md"
    mutate(readme, "## 快速开始", "`immich-cn-random-asset-v1.zip`\n\n## 快速开始")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "未登记的发布资产名" in result.stdout


# --------------------------------------------------------------------------
# check_workflows.py
# --------------------------------------------------------------------------


def test_inspect_retry_recovers_from_transient_429(tmp_path: Path) -> None:
    """GHCR 一次瞬时限流不应让完整数据构建在变化判断阶段终止。"""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls"
    docker = bin_dir / "docker"
    docker.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
count=0
if [ -f "$DOCKER_CALLS" ]; then
  count="$(wc -c < "$DOCKER_CALLS")"
fi
printf x >> "$DOCKER_CALLS"
if [ "$count" -lt 2 ]; then
  echo "unexpected status from GET: 429 Too Many Requests" >&2
  exit 1
fi
printf '{"digest":"sha256:ok"}\\n'
""",
        encoding="utf-8",
    )
    docker.chmod(0o755)

    result = subprocess.run(
        [
            "bash",
            str(REPO_ROOT / "scripts" / "docker-imagetools-inspect-retry.sh"),
            "ghcr.io/example/image:tag",
            "{{json .Manifest}}",
        ],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "DOCKER_CALLS": str(calls),
            "DOCKER_RETRY_BASE_DELAY_SECONDS": "0",
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
        },
    )

    assert result.returncode == 0, result.stderr
    assert calls.read_text(encoding="utf-8") == "xxx"
    assert result.stdout == '{"digest":"sha256:ok"}\n'


def test_check_workflows_detects_missing_concurrency_for_legacy_on_key() -> None:
    workflow = {True: {"schedule": [{"cron": "5 23 * * *"}]}}
    errors: list[str] = []
    check_workflows.check_concurrency(Path("workflow.yml"), workflow, errors)
    assert errors and "concurrency" in errors[0]


def test_check_workflows_passes_on_repo_copy(repo_copy: Path) -> None:
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 0, result.stdout + result.stderr


def test_release_checks_packed_dist_before_upload() -> None:
    """自动更新和版本发布共用的构建作业必须校验实际上传的 dist。"""
    workflow = check_workflows.load(REPO_ROOT / ".github/workflows/_build-data.yml")
    steps = workflow["jobs"]["build"]["steps"]
    build = next(i for i, step in enumerate(steps) if step.get("run", "").startswith("immich-cn all "))
    upload = next(i for i, step in enumerate(steps) if "uses" in step and step.get("with", {}).get("path") == "dist")
    assert any(
        step.get("run", "").strip() == "python scripts/check_artifacts.py dist"
        and "if" not in step
        and not step.get("continue-on-error")
        for step in steps[build + 1 : upload]
    ), "打包后、上传前必须无条件校验 dist，失败时停止发布"


def test_check_workflows_detects_run_block_interpolation(repo_copy: Path) -> None:
    workflow = repo_copy / ".github" / "workflows" / "_build-data.yml"
    mutate(workflow, '--patterns "$INPUT_PATTERNS"', '--patterns "${{ inputs.patterns }}"')
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "run 块直接插值" in result.stdout


def test_check_workflows_detects_unpinned_action(repo_copy: Path) -> None:
    """外部 Action 使用可重定向的 vN 标签时必须失败。"""
    workflow = repo_copy / ".github" / "workflows" / "ci.yml"
    mutate(
        workflow,
        "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7",
        "actions/checkout@v7",
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "未固定到 40 位 commit SHA" in result.stdout


def test_check_workflows_detects_top_level_write_permissions(repo_copy: Path) -> None:
    workflow = repo_copy / ".github" / "workflows" / "update-data.yml"
    mutate(
        workflow,
        "permissions:\n  contents: read\n\nenv:",
        "permissions:\n  contents: write\n\nenv:",
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "顶层 permissions 含 write" in result.stdout


def test_check_workflows_detects_continue_on_error(repo_copy: Path) -> None:
    """continue-on-error 会把失败的门禁变成绿色，属于最典型的假通过。"""
    workflow = repo_copy / ".github" / "workflows" / "ci.yml"
    mutate(
        workflow,
        "      - name: 六维质量评分卡\n",
        "      - name: 六维质量评分卡\n        continue-on-error: true\n",
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "continue-on-error" in result.stdout


def test_check_workflows_detects_delete_then_recreate_release(repo_copy: Path) -> None:
    workflow = repo_copy / ".github" / "workflows" / "update-data.yml"
    mutate(
        workflow,
        '            echo "上游数据、构建配置与发布器修订均无变化，已跳过发布与镜像推送。"',
        "            gh release delete auto-release --yes --cleanup-tag || true\n"
        "            gh release create auto-release dist/*\n"
        '            echo "上游数据、构建配置与发布器修订均无变化，已跳过发布与镜像推送。"',
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "先删除后重建" in result.stdout


def test_check_workflows_detects_release_metadata_before_assets(repo_copy: Path) -> None:
    workflow = repo_copy / ".github" / "workflows" / "update-data.yml"
    mutate(
        workflow,
        '            echo "上游数据、构建配置与发布器修订均无变化，已跳过发布与镜像推送。"',
        "            gh release edit probe --title new\n"
        "            gh release upload probe dist/*\n"
        '            echo "上游数据、构建配置与发布器修订均无变化，已跳过发布与镜像推送。"',
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "替换资产前更新了元数据" in result.stdout


def test_check_workflows_requires_release_asset_reconciliation(repo_copy: Path) -> None:
    """滚动 Release 清理后必须验证 dist 与 Release 资产完全一致。"""
    workflow = repo_copy / ".github" / "workflows" / "update-data.yml"
    mutate(
        workflow,
        "python scripts/cleanup.py --verify-release-assets auto-release --dist-dir dist",
        "true",
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "post-cleanup verification" in result.stdout


def test_check_workflows_rejects_immutable_snapshot_regression(repo_copy: Path) -> None:
    workflow = repo_copy / ".github" / "workflows" / "update-data.yml"
    mutate(
        workflow,
        '            revision_tag="data-${DATE}-sha-${short_sha}"',
        '            revision_tag="data-${DATE}"',
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "未创建 data-DATE-sha-短提交" in result.stdout


def test_check_workflows_requires_image_supply_chain(repo_copy: Path) -> None:
    workflow = repo_copy / ".github" / "workflows" / "_build-data.yml"
    mutate(
        workflow,
        '          cosign sign --yes "ghcr.io/${GITHUB_REPOSITORY}@${DATA_DIGEST}"\n'
        '          cosign sign --yes "ghcr.io/${GITHUB_REPOSITORY}-server@${SERVER_DIGEST}"',
        '          echo "skip cosign"',
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "缺少数据或 server 镜像的 Cosign keyless 签名" in result.stdout


def test_check_workflows_requires_cosign_verification(repo_copy: Path) -> None:
    workflow = repo_copy / ".github" / "workflows" / "_build-data.yml"
    mutate(workflow, "cosign verify", "true")
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "Cosign verification" in result.stdout


def test_check_workflows_requires_server_base_digest(repo_copy: Path) -> None:
    workflow = repo_copy / ".github" / "workflows" / "_build-data.yml"
    mutate(workflow, "IMMICH_BASE_DIGEST=@${BASE_DIGEST}", "IMMICH_BASE_DIGEST=")
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "base digest" in result.stdout


def test_check_workflows_requires_ghcr_inspect_retry(repo_copy: Path) -> None:
    """base digest 查询绕过重试包装时，一次 GHCR 429 仍会中断数据构建。"""
    workflow = repo_copy / ".github" / "workflows" / "_build-data.yml"
    mutate(
        workflow,
        "            bash scripts/docker-imagetools-inspect-retry.sh \"$base_image\" '{{json .Manifest}}' \\\n",
        "            docker buildx imagetools inspect \"$base_image\" --format '{{json .Manifest}}' \\\n",
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "base digest 查询未使用瞬时限流重试" in result.stdout


def test_check_workflows_requires_data_base_mirror_fallback(repo_copy: Path) -> None:
    """Public ECR 持续限流时，数据镜像构建必须能切换到同摘要镜像源。"""
    workflow = repo_copy / ".github" / "workflows" / "_build-data.yml"
    mutate(
        workflow,
        '              *) base_image="mirror.gcr.io/library/alpine:3.24@sha256:'
        '3f4d6b32e26703c6082839234f43769d5046b3ac7c910033911d1e71d8cd630a" ;;\n',
        '              *) base_image="public.ecr.aws/docker/library/alpine:3.24@sha256:'
        '3f4d6b32e26703c6082839234f43769d5046b3ac7c910033911d1e71d8cd630a" ;;\n',
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "镜像源回退" in result.stdout


def test_check_workflows_requires_data_base_build_arg(repo_copy: Path) -> None:
    """只预拉镜像源而不把实际来源传给 Dockerfile 仍会回退访问 Public ECR。"""
    workflow = repo_copy / ".github" / "workflows" / "_build-data.yml"
    mutate(workflow, '              --build-arg "BASE_IMAGE=${base_image}" \\\n', "")
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "BASE_IMAGE" in result.stdout


def test_check_workflows_requires_ci_data_base_fallback(repo_copy: Path) -> None:
    """Docker 冒烟构建也必须使用同一套镜像源回退，不能只修改发布工作流。"""
    workflow = repo_copy / ".github" / "workflows" / "ci.yml"
    mutate(
        workflow,
        '          data_mirror="mirror.gcr.io/library/alpine:3.24@sha256:'
        '3f4d6b32e26703c6082839234f43769d5046b3ac7c910033911d1e71d8cd630a"\n',
        '          data_mirror="$data_base"\n',
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "镜像源回退" in result.stdout


def test_check_workflows_requires_fallback_variable_in_same_step(repo_copy: Path) -> None:
    """只写 GITHUB_ENV 不会让同一预拉取步骤中的后续变量立即可用。"""
    workflow = repo_copy / ".github" / "workflows" / "ci.yml"
    mutate(workflow, '            printf -v "$variable" \'%s\' "$image"\n', "")
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "当前 Shell 变量" in result.stdout


def test_check_workflows_requires_ci_server_base_fallback(repo_copy: Path) -> None:
    """Docker 冒烟构建的 alpine:3.21 也必须支持同摘要镜像回退。"""
    workflow = repo_copy / ".github" / "workflows" / "ci.yml"
    mutate(
        workflow,
        '          server_mirror="mirror.gcr.io/library/alpine:3.21@sha256:'
        'ce64758a109eb420d874a118f87920e625e12d3634e03b4a5573fd9f6e5d3507"\n',
        '          server_mirror="$server_base"\n',
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "alpine:3.21" in result.stdout


def test_check_workflows_requires_ci_nginx_fallback(repo_copy: Path) -> None:
    """Nginx 配置校验镜像也必须支持同摘要镜像回退。"""
    workflow = repo_copy / ".github" / "workflows" / "ci.yml"
    mutate(
        workflow,
        '          nginx_mirror="mirror.gcr.io/library/nginx:1.29-alpine@sha256:'
        '5616878291a2eed594aee8db4dade5878cf7edcb475e59193904b198d9b830de"\n',
        '          nginx_mirror="$nginx_base"\n',
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "nginx:1.29-alpine" in result.stdout


def test_check_workflows_requires_nginx_runtime_image(repo_copy: Path) -> None:
    """预拉取回退镜像后，Nginx 校验不能继续绕过实际可用的 NGINX_IMAGE。"""
    workflow = repo_copy / ".github" / "workflows" / "ci.yml"
    mutate(workflow, '            "$NGINX_IMAGE" \\\n', "            nginx:1.29-alpine \\\n")
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "NGINX_IMAGE" in result.stdout


def test_check_workflows_requires_ci_server_build_image(repo_copy: Path) -> None:
    """server 冒烟构建不能绕过实际可用的基础镜像和固定摘要。"""
    workflow = repo_copy / ".github" / "workflows" / "ci.yml"
    mutate(
        workflow,
        '            --build-arg "IMMICH_BASE=${SERVER_BASE_IMAGE}" \\\n',
        "            --build-arg IMMICH_BASE=public.ecr.aws/docker/library/alpine \\\n",
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "SERVER_BASE_IMAGE" in result.stdout


def test_check_workflows_requires_ci_server_build_digest(repo_copy: Path) -> None:
    """server 冒烟构建必须使用回退镜像对应的摘要。"""
    workflow = repo_copy / ".github" / "workflows" / "ci.yml"
    mutate(
        workflow,
        '            --build-arg "IMMICH_BASE_DIGEST=${SERVER_BASE_DIGEST}" \\\n',
        "",
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "固定实际基础镜像摘要" in result.stdout


def test_check_workflows_requires_base_digest_in_change_detection(repo_copy: Path) -> None:
    workflow = repo_copy / ".github" / "workflows" / "_build-data.yml"
    text = workflow.read_text(encoding="utf-8")
    assert "previous_base_digest" in text
    workflow.write_text(text.replace("previous_base_digest", "previous_base"), encoding="utf-8")
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "重建判断" in result.stdout


def test_check_workflows_requires_data_image_in_change_detection(repo_copy: Path) -> None:
    """data image 缺失时不能因 fingerprint 未变而跳过重建。"""
    workflow = repo_copy / ".github" / "workflows" / "_build-data.yml"
    text = workflow.read_text(encoding="utf-8")
    assert "previous_data_digest" in text
    workflow.write_text(text.replace("previous_data_digest", "previous_data"), encoding="utf-8")
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "data image 存在性" in result.stdout


def test_check_workflows_requires_release_assets_in_change_detection(repo_copy: Path) -> None:
    """Release 资产缺失或多出时不能因 fingerprint 未变而跳过发布。"""
    workflow = repo_copy / ".github" / "workflows" / "_build-data.yml"
    text = workflow.read_text(encoding="utf-8")
    assert "release_assets_ok" in text
    workflow.write_text(text.replace("release_assets_ok", "release_assets"), encoding="utf-8")
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "Release asset 集合" in result.stdout


def test_check_workflows_requires_release_asset_digests_in_change_detection(repo_copy: Path) -> None:
    """Release 资产同名但内容损坏时不能因 fingerprint 未变而跳过发布。"""
    workflow = repo_copy / ".github" / "workflows" / "_build-data.yml"
    mutate(
        workflow,
        "python scripts/cleanup.py --verify-release-assets auto-release --dist-dir dist",
        "true",
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "Release asset 内容摘要" in result.stdout


def test_check_workflows_requires_snapshot_in_change_detection(repo_copy: Path) -> None:
    """最新 data-* 快照缺失或 fingerprint 不一致时不能跳过发布。"""
    workflow = repo_copy / ".github" / "workflows" / "_build-data.yml"
    text = workflow.read_text(encoding="utf-8")
    assert "snapshot_ok" in text
    workflow.write_text(text.replace("snapshot_ok", "snapshot_check"), encoding="utf-8")
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "不可变快照" in result.stdout


def test_check_workflows_requires_full_stack_smoke(repo_copy: Path) -> None:
    workflow = repo_copy / ".github" / "workflows" / "_build-data.yml"
    mutate(
        workflow,
        '            if grep -q "Geodata import completed" server-smoke.log; then',
        "            if true; then",
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "缺少 PostgreSQL/Redis/Immich 完整服务栈导入冒烟" in result.stdout


def test_check_workflows_requires_database_import_probe(repo_copy: Path) -> None:
    workflow = repo_copy / ".github" / "workflows" / "_build-data.yml"
    text = workflow.read_text(encoding="utf-8")
    assert "SELECT count(*) FROM geodata_places" in text
    workflow.write_text(text.replace("SELECT count(*) FROM geodata_places", "SELECT 1"), encoding="utf-8")
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "geodata_places" in result.stdout


def test_check_workflows_requires_api_config_probe(repo_copy: Path) -> None:
    workflow = repo_copy / ".github" / "workflows" / "_build-data.yml"
    mutate(workflow, "/api/server/config", "/api/server/version")
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "API/config" in result.stdout


def test_check_workflows_requires_current_map_config_fields(repo_copy: Path) -> None:
    workflow = repo_copy / ".github" / "workflows" / "_build-data.yml"
    mutate(workflow, "mapLightStyleUrl", "legacyMapLightStyleUrl")
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "地图配置字段" in result.stdout


def test_check_workflows_requires_distinct_oci_version_and_data_date(repo_copy: Path) -> None:
    workflow = repo_copy / ".github" / "workflows" / "_build-data.yml"
    mutate(workflow, "org.immich-cn.data-date", "org.immich-cn.unlabeled-date")
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "OCI version 未使用项目版本" in result.stdout


def test_check_workflows_requires_versioned_image_tag(repo_copy: Path) -> None:
    workflow = repo_copy / ".github" / "workflows" / "release.yml"
    mutate(workflow, "      image-version: ${{ inputs.version }}", '      image-version: ""')
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "未把 Release 版本传递给镜像构建" in result.stdout


def test_check_workflows_requires_project_version_consistency(repo_copy: Path) -> None:
    workflow = repo_copy / ".github" / "workflows" / "release.yml"
    mutate(workflow, "repo_version=", "unchecked_version=")
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "缺少输入版本与 pyproject.toml 的一致性检查" in result.stdout


def test_check_workflows_requires_versioned_release_images(repo_copy: Path) -> None:
    """版本化 Release 不能关闭 image push，否则不会产生对应 package tag。"""
    workflow = repo_copy / ".github" / "workflows" / "release.yml"
    mutate(
        workflow,
        "          PUSH_IMAGES: ${{ inputs.push-images }}\n",
        "",
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "image version tag" in result.stdout


def test_check_workflows_requires_post_build_versioned_image_tags(repo_copy: Path) -> None:
    """创建 GitHub Release 前必须验证构建产出的两个 image version tag。"""
    workflow = repo_copy / ".github" / "workflows" / "release.yml"
    mutate(
        workflow,
        "      - name: 验证 Immich 对齐版本镜像标签\n",
        "      - name: disabled verification\n",
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "创建 Release 前未验证" in result.stdout


def test_check_workflows_requires_version_tag_digest_match(repo_copy: Path) -> None:
    """version tag 指向的 digest 必须与本次 build 输出一致。"""
    workflow = repo_copy / ".github" / "workflows" / "release.yml"
    mutate(
        workflow,
        'test "$actual_server_digest" = "$EXPECTED_SERVER_DIGEST"\n',
        'test -n "$EXPECTED_SERVER_DIGEST"\n',
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "digest" in result.stdout


def test_check_workflows_rejects_vacuous_versioned_release_image_guard(repo_copy: Path) -> None:
    """保留 push-images 文案但把拒绝条件改成恒假时，护栏必须失败。"""
    workflow = repo_copy / ".github" / "workflows" / "release.yml"
    mutate(
        workflow,
        'if [ "$PUSH_IMAGES" != "true" ]; then',
        "if false; then",
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "未实际拒绝 push-images=false" in result.stdout


def test_check_workflows_requires_release_preflight_checkout(repo_copy: Path) -> None:
    workflow = repo_copy / ".github" / "workflows" / "release.yml"
    mutate(
        workflow,
        "  validate:\n"
        "    name: 检查版本可用性\n"
        "    runs-on: ubuntu-latest\n"
        "    timeout-minutes: 10\n"
        "    permissions:\n"
        "      contents: read\n"
        "    steps:\n"
        "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7\n"
        "        with:\n"
        "          persist-credentials: false\n",
        "  validate:\n"
        "    name: 检查版本可用性\n"
        "    runs-on: ubuntu-latest\n"
        "    timeout-minutes: 10\n"
        "    permissions:\n"
        "      contents: read\n"
        "    steps:\n",
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "validate 缺少 checkout" in result.stdout


def test_check_workflows_requires_release_failure_notifier(repo_copy: Path) -> None:
    workflow = repo_copy / ".github" / "workflows" / "release.yml"
    mutate(workflow, "    if: failure()\n", "    if: false()\n")
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "版本化发布失败告警" in result.stdout


def test_check_workflows_requires_cleanup_apply_policy(repo_copy: Path) -> None:
    workflow = repo_copy / ".github" / "workflows" / "cleanup.yml"
    mutate(
        workflow,
        "          APPLY: ${{ github.event_name == 'schedule' || inputs.apply }}",
        "          APPLY: false",
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "定时任务没有自动切换为 apply" in result.stdout


def test_check_workflows_requires_cleanup_modes_after_general_plan(repo_copy: Path) -> None:
    """专项清理必须补充常规保留策略，不能替代它。"""
    workflow = repo_copy / ".github" / "workflows" / "cleanup.yml"
    mutate(workflow, '          python scripts/cleanup.py "${general[@]}"\n', "")
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "常规保留策略" in result.stdout


def test_check_workflows_requires_cleanup_failure_notifier(repo_copy: Path) -> None:
    """清理工作流失败时必须创建告警，不能只把失败留在 Actions 历史里。"""
    workflow = repo_copy / ".github" / "workflows" / "cleanup.yml"
    mutate(
        workflow,
        "  notify-failure:\n    name: Notify Failure\n    needs: [cleanup, resolve-previous-failure]\n    if: failure()\n",
        "  notify-failure:\n    name: Notify Failure\n    needs: [cleanup, resolve-previous-failure]\n    if: false()\n",
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "缺少 cleanup 失败告警 job" in result.stdout


def test_check_workflows_rejects_cleanup_dry_run_closing_failure_issue(repo_copy: Path) -> None:
    """手工 dry-run 成功不得收敛此前的清理失败告警，只有实际执行或定时运行才算恢复。"""
    workflow = repo_copy / ".github" / "workflows" / "cleanup.yml"
    mutate(
        workflow,
        "  resolve-previous-failure:\n    name: Resolve Previous Failure\n    needs: cleanup\n"
        "    if: success() && (github.event_name == 'schedule' || inputs.apply == true)\n",
        "  resolve-previous-failure:\n    name: Resolve Previous Failure\n    needs: cleanup\n    if: success()\n",
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "dry-run" in result.stdout


def test_check_workflows_requires_cleanup_notifier_issue_permission(repo_copy: Path) -> None:
    """缺少 issues: write 时告警步骤会失败，护栏必须直接拦下。"""
    workflow = repo_copy / ".github" / "workflows" / "cleanup.yml"
    mutate(
        workflow,
        "  notify-failure:\n"
        "    name: Notify Failure\n"
        "    needs: [cleanup, resolve-previous-failure]\n"
        "    if: failure()\n"
        "    runs-on: ubuntu-latest\n"
        "    timeout-minutes: 10\n"
        "    permissions:\n"
        "      contents: read\n"
        "      issues: write\n",
        "  notify-failure:\n"
        "    name: Notify Failure\n"
        "    needs: [cleanup, resolve-previous-failure]\n"
        "    if: failure()\n"
        "    runs-on: ubuntu-latest\n"
        "    timeout-minutes: 10\n"
        "    permissions:\n"
        "      contents: read\n",
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "缺少 issues: write" in result.stdout


def test_check_workflows_detects_unscoped_cleanup_issue_search(repo_copy: Path) -> None:
    """清理告警搜索漏掉 automation 标签时可能误关用户 issue。"""
    workflow = repo_copy / ".github" / "workflows" / "cleanup.yml"
    mutate(
        workflow,
        "            --label automation --search '自动清理失败 in:title' \\\n",
        "            --search '自动清理失败 in:title' \\\n",
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "未限定 automation 标签" in result.stdout


def test_check_workflows_detects_unscoped_automation_issue_search(repo_copy: Path) -> None:
    """自动化告警搜索必须限定 automation 标签，防止误关用户 issue。"""
    workflow = repo_copy / ".github" / "workflows" / "update-data.yml"
    mutate(
        workflow,
        '          number="$(gh issue list --repo "$GITHUB_REPOSITORY" --state open \\\n'
        "            --label automation \\\n"
        "            --search '自动更新数据失败 in:title' \\\n",
        '          number="$(gh issue list --repo "$GITHUB_REPOSITORY" --state open \\\n'
        "            --search '自动更新数据失败 in:title' \\\n",
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "未限定 automation 标签" in result.stdout


def test_check_workflows_detects_incomplete_failure_notifier(repo_copy: Path) -> None:
    """失败通知必须覆盖 no-change 与告警收敛 job，否则它们失败时静默无告警。"""
    workflow = repo_copy / ".github" / "workflows" / "update-data.yml"
    mutate(
        workflow,
        "  notify-failure:\n    name: Notify Failure\n    needs: [build, release, no-change, resolve-previous-failure]\n",
        "  notify-failure:\n    name: Notify Failure\n    needs: [build, release, no-change]\n",
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "notify-failure 的 needs 未覆盖" in result.stdout


def test_check_workflows_rejects_always_for_dependency_guard(repo_copy: Path) -> None:
    """always() 会绕过依赖失败，必须继续逐个判断 needs。"""
    workflow = repo_copy / ".github" / "workflows" / "update-data.yml"
    mutate(
        workflow,
        "    if: ${{ !cancelled() && needs.build.result == 'success' && "
        "(needs.release.result == 'success' || needs.release.result == 'skipped') && "
        "(needs.no-change.result == 'success' || needs.no-change.result == 'skipped') }}",
        "    if: ${{ always() }}",
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "只判断了部分依赖" in result.stdout


def test_check_workflows_rejects_incomplete_no_change_resolution_guard(repo_copy: Path) -> None:
    """no-change 失败时不能关闭既有告警。"""
    workflow = repo_copy / ".github" / "workflows" / "update-data.yml"
    mutate(
        workflow,
        " && (needs.no-change.result == 'success' || needs.no-change.result == 'skipped')",
        "",
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "只判断了部分依赖" in result.stdout


def test_check_workflows_requires_published_url_verification(repo_copy: Path) -> None:
    """发布流程必须自检文档承诺的固定下载地址。"""
    workflow = repo_copy / ".github" / "workflows" / "update-data.yml"
    mutate(
        workflow,
        '/releases/latest/download/immich-cn-geodata-admin2-default-v1.zip"',
        '/releases/download/auto-release/immich-cn-geodata-admin2-default-v1.zip"',
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "固定下载地址" in result.stdout


def test_check_workflows_requires_compose_example_validation(repo_copy: Path) -> None:
    """CI 必须用 docker compose config 校验 examples/，否则文档示例会悄悄失效。"""
    workflow = repo_copy / ".github" / "workflows" / "ci.yml"
    mutate(workflow, 'docker compose -f "$file" config >/dev/null', "true")
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "docker compose config" in result.stdout


def test_check_workflows_requires_all_compose_examples(repo_copy: Path) -> None:
    """新增 compose 示例后，CI 不能只校验旧的固定文件列表。"""
    workflow = repo_copy / ".github" / "workflows" / "ci.yml"
    mutate(
        workflow,
        'cp examples/compose.*.yml "$workdir/"',
        'cp examples/compose.server.yml examples/compose.volume.yml "$workdir/"',
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "通配符覆盖全部 compose 示例" in result.stdout


def test_check_workflows_requires_nginx_config_validation(repo_copy: Path) -> None:
    """Nginx 加速配置必须经过真实语法检查，不能只检查 YAML 挂载路径。"""
    workflow = repo_copy / ".github" / "workflows" / "ci.yml"
    mutate(workflow, "nginx -t", "nginx -T")
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "nginx -t" in result.stdout


def test_check_workflows_rejects_non_canonical_own_ghcr_suffix(repo_copy: Path) -> None:
    """错误镜像名必须被 CI 拦住：改成 ...-typo 后冒烟构建仍然会用本地镜像全绿。"""
    workflow = repo_copy / ".github" / "workflows" / "_build-data.yml"
    mutate(
        workflow,
        "ghcr.io/${GITHUB_REPOSITORY}-server:latest",
        "ghcr.io/${GITHUB_REPOSITORY}-server-typo:latest",
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "-server-typo" in result.stdout


def test_check_workflows_rejects_non_canonical_hardcoded_package(repo_copy: Path) -> None:
    """写死 owner 或包名时拼错同样要失败。"""
    workflow = repo_copy / ".github" / "workflows" / "release.yml"
    text = workflow.read_text(encoding="utf-8")
    workflow.write_text(
        text + "\n# 参考镜像：ghcr.io/weebes/immich-cn:latest\n",
        encoding="utf-8",
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "weebes/immich-cn" in result.stdout


def test_check_docs_rejects_v_prefixed_image_tag(repo_copy: Path) -> None:
    """镜像 tag 不带 v 前缀；写成 v3.3.0.1 会让用户 pull 直接 not found。"""
    packages = repo_copy / "docs" / "packages.md"
    mutate(packages, "ghcr.io/webees/immich-cn:3.3.0.1", "ghcr.io/webees/immich-cn:v3.3.0.1")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "不符合发布契约" in result.stdout


def test_check_docs_requires_current_project_version_image_example(repo_copy: Path) -> None:
    """镜像示例必须包含当前四段式项目版本，不能退回三段式。"""
    packages = repo_copy / "docs" / "packages.md"
    mutate(packages, "ghcr.io/webees/immich-cn:3.3.0.1", "ghcr.io/webees/immich-cn:3.3.0")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "当前项目版本" in result.stdout


def test_check_docs_requires_concrete_image_tag_example(repo_copy: Path) -> None:
    """没有任何具体 tag 示例时护栏会失效，必须显式报错而不是静默通过。"""
    changed = 0
    for path in [repo_copy / "README.md", *(repo_copy / "docs").glob("*.md")]:
        text = path.read_text(encoding="utf-8")
        replaced = text.replace("ghcr.io/webees/immich-cn:", "ghcr.io/webees/immich-cn@").replace(
            "ghcr.io/webees/immich-cn-server:", "ghcr.io/webees/immich-cn-server@"
        )
        if replaced != text:
            path.write_text(replaced, encoding="utf-8")
            changed += 1
    assert changed > 0, "测试前提：至少有一个文档包含具体镜像 tag 示例"

    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "护栏可能已失效" in result.stdout


def test_check_docs_requires_referrer_tag_explanation(repo_copy: Path) -> None:
    """Packages 页面上的 sha256-<digest> referrer tag 必须被解释，否则读者会当成镜像。"""
    packages = repo_copy / "docs" / "packages.md"
    mutate(packages, "OCI 引用对象", "容器镜像")
    result = run_checker(repo_copy, "check_docs.py")
    assert result.returncode == 1
    assert "引用标签" in result.stdout


def test_check_workflows_requires_update_monitor(repo_copy: Path) -> None:
    """缺少更新监控时，定时任务停摆将无人发现，必须直接失败。"""
    (repo_copy / ".github" / "workflows" / "monitor-update.yml").unlink()
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "monitor-update.yml" in result.stdout


def test_check_workflows_requires_update_monitor_schedule(repo_copy: Path) -> None:
    """监控没有 schedule 触发就永远只在手动执行时才检查。"""
    workflow = repo_copy / ".github" / "workflows" / "monitor-update.yml"
    mutate(workflow, "\n  schedule:\n", "\n  schedule-disabled:\n")
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "schedule" in result.stdout


def test_check_workflows_requires_monitor_target(repo_copy: Path) -> None:
    """监控必须盯住真实的 update-data.yml，否则只会在错误的空集合上判健康。"""
    workflow = repo_copy / ".github" / "workflows" / "monitor-update.yml"
    mutate(workflow, "--workflow update-data.yml", "--workflow some-other.yml")
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "update-data.yml" in result.stdout


def test_check_workflows_requires_monitor_self_failure_path(repo_copy: Path) -> None:
    """监控 API/令牌错误必须与更新停摆分开告警，不能被误报成调度停摆。"""
    workflow = repo_copy / ".github" / "workflows" / "monitor-update.yml"
    mutate(workflow, "更新监控检查失败", "监控异常")
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "误报为停摆" in result.stdout


def test_check_workflows_requires_immich_search_predicate(repo_copy: Path) -> None:
    """地点搜索 smoke 必须用 Immich 的 %>> 谓词，缺失即失败。"""
    workflow = repo_copy / ".github" / "workflows" / "_build-data.yml"
    mutate(
        workflow,
        "WHERE f_unaccent(name) %>> f_unaccent('$query')",
        "WHERE f_unaccent(name) LIKE f_unaccent('$query')",
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "searchPlaces" in result.stdout


def test_check_workflows_rejects_like_based_place_search(repo_copy: Path) -> None:
    """把地点搜索断言改回 name LIKE 属于假通过，必须被拦下。"""
    workflow = repo_copy / ".github" / "workflows" / "_build-data.yml"
    mutate(
        workflow,
        "          for query in 苏州市 苏州 Suzhou 蘇州 昆山; do",
        '          suzhou_count="$(docker exec "$postgres" psql -U immich -d immich -tAc "SELECT count(*) '
        "FROM geodata_places WHERE name LIKE '苏州市%';\")\"\n"
        '          test "$suzhou_count" -gt 0\n'
        "          for query in 苏州市 苏州 Suzhou 蘇州 昆山; do",
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "假通过" in result.stdout


def test_check_workflows_requires_actionlint_ci_step(repo_copy: Path) -> None:
    """CI 缺少 actionlint 时 workflow 语法与 shell 问题可能无人拦截。"""
    workflow = repo_copy / ".github" / "workflows" / "ci.yml"
    mutate(
        workflow,
        "      - name: 校验 GitHub Actions 工作流\n",
        "      - name: disabled actionlint\n",
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "actionlint" in result.stdout


def test_check_workflows_requires_image_size_budget(repo_copy: Path) -> None:
    """CI 必须保留镜像尺寸预算，避免重新引入整包语言文件或额外包层。"""
    workflow = repo_copy / ".github" / "workflows" / "ci.yml"
    text = workflow.read_text(encoding="utf-8")
    assert "IMAGE_SIZE_BUDGET_BYTES" in text
    workflow.write_text(text.replace("IMAGE_SIZE_BUDGET_BYTES", "REMOVED_SIZE_BUDGET"), encoding="utf-8")
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "镜像尺寸" in result.stdout or "语言包最小化" in result.stdout


def test_check_workflows_requires_china_timezone(repo_copy: Path) -> None:
    """工作流不能继续依赖 runner 的 UTC 生成中国用户可见日期。"""
    workflow = repo_copy / ".github" / "workflows" / "ci.yml"
    text = workflow.read_text(encoding="utf-8")
    assert "TZ: Asia/Shanghai" in text
    workflow.write_text(text.replace("TZ: Asia/Shanghai", "TZ: UTC"), encoding="utf-8")
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "TZ: Asia/Shanghai" in result.stdout


def test_check_workflows_detects_illegal_key_on_reusable_job(repo_copy: Path) -> None:
    """这次修复过的真实事故：reusable 调用 job 上出现 timeout-minutes。"""
    workflow = repo_copy / ".github" / "workflows" / "update-data.yml"
    mutate(
        workflow,
        "    uses: ./.github/workflows/_build-data.yml\n    secrets: inherit\n",
        "    uses: ./.github/workflows/_build-data.yml\n    secrets: inherit\n    timeout-minutes: 90\n",
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "timeout-minutes" in result.stdout


def test_check_workflows_detects_dangling_step_reference(repo_copy: Path) -> None:
    """引用不存在的 step id 时表达式会静默为空，必须被静态拦下。"""
    workflow = repo_copy / ".github" / "workflows" / "_build-data.yml"
    mutate(workflow, "steps.meta.outputs.date", "steps.nonexistent.outputs.date")
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "不存在的 step id" in result.stdout


def test_check_workflows_detects_undeclared_reusable_output(repo_copy: Path) -> None:
    """引用被调用工作流未声明的 output 同样会静默为空。"""
    workflow = repo_copy / ".github" / "workflows" / "update-data.yml"
    mutate(workflow, "needs.build.outputs.changed", "needs.build.outputs.changed_typo")
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "未声明的输出" in result.stdout


def test_check_workflows_detects_missing_hash_files_path(repo_copy: Path) -> None:
    """hashFiles 指向不存在的路径时该维度静默为空，必须被静态拦下。"""
    workflow = repo_copy / ".github" / "workflows" / "_build-data.yml"
    mutate(workflow, "hashFiles('src/immich_cn/settings.py')", "hashFiles('src/immich_cn/config.py')")
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "hashFiles 引用了不存在的路径" in result.stdout


def test_check_workflows_allows_hash_files_globs(repo_copy: Path) -> None:
    """glob 形式的 hashFiles 参数不要求字面路径存在，避免误报。"""
    workflow = repo_copy / ".github" / "workflows" / "_build-data.yml"
    mutate(
        workflow,
        "hashFiles('src/immich_cn/settings.py')",
        "hashFiles('src/immich_cn/*.py')",
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 0, result.stdout


def test_check_workflows_requires_checkout_credential_isolation(repo_copy: Path) -> None:
    """checkout 默认把 token 写进 .git/config，缺少 persist-credentials: false 必须被拦下。"""
    workflow = repo_copy / ".github" / "workflows" / "cleanup.yml"
    mutate(
        workflow,
        "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7\n"
        "        with:\n"
        "          persist-credentials: false\n",
        "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7\n",
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "persist-credentials" in result.stdout


def test_check_workflows_rejects_vacuous_checkout_guard(repo_copy: Path) -> None:
    """全部 checkout 步骤消失时必须报错，避免护栏静默失效。"""
    pattern = (
        "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7\n"
        "        with:\n"
        "          persist-credentials: false\n"
    )
    removed = 0
    for workflow in sorted((repo_copy / ".github" / "workflows").glob("*.yml")):
        text = workflow.read_text(encoding="utf-8")
        if pattern not in text:
            continue
        removed += text.count(pattern)
        workflow.write_text(text.replace(pattern, ""), encoding="utf-8")
    assert removed > 0, "实验前提：仓库中应存在 checkout 步骤"
    remaining = [
        path
        for path in sorted((repo_copy / ".github" / "workflows").glob("*.yml"))
        if "actions/checkout@" in path.read_text(encoding="utf-8")
    ]
    assert not remaining, f"实验前提：checkout 应被全部移除，仍剩 {remaining}"
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "凭据持久化护栏可能已失效" in result.stdout


def test_check_workflows_detects_unknown_required_check(repo_copy: Path) -> None:
    """CONTRIBUTING 声明的 required check 必须真的有 job 会产生。"""
    contributing = repo_copy / "CONTRIBUTING.md"
    mutate(contributing, "`静态检查与单元测试 (Python 3.12)`", "`静态检查与单元测试 (Python 3.10)`")
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "没有任何工作流 job 会产生" in result.stdout


def test_check_workflows_detects_required_check_matrix_drift(repo_copy: Path) -> None:
    """matrix 值变化会让 required check 名消失，护栏必须展开模板而不是比对字面量。"""
    workflow = repo_copy / ".github" / "workflows" / "ci.yml"
    mutate(
        workflow,
        "    name: 静态检查与单元测试 (Python 3.12)\n    runs-on: ubuntu-latest\n",
        "    name: 静态检查与单元测试 (Python ${{ matrix.python-version }})\n"
        "    runs-on: ubuntu-latest\n"
        "    strategy:\n"
        "      fail-fast: false\n"
        "      matrix:\n"
        '        python-version: ["3.10"]\n',
    )
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "Python 3.12" in result.stdout


def test_check_workflows_detects_duplicate_required_check(repo_copy: Path) -> None:
    """同名 job 由第二个工作流产生时存在混淆风险，必须报出。"""
    workflow = repo_copy / ".github" / "workflows" / "cleanup.yml"
    mutate(workflow, "    name: 清理 Release / Actions / GHCR\n", "    name: Docker 冒烟构建\n")
    result = run_checker(repo_copy, "check_workflows.py")
    assert result.returncode == 1
    assert "同名混淆风险" in result.stdout


# --------------------------------------------------------------------------
# check_shell.py
# --------------------------------------------------------------------------


def test_check_shell_passes_on_repo_copy(repo_copy: Path) -> None:
    result = run_checker(repo_copy, "check_shell.py")
    assert result.returncode == 0, result.stdout + result.stderr


def test_check_shell_requires_flag_documentation(repo_copy: Path) -> None:
    """实现了 CLI 参数却没在文件注释里说明时必须报错。"""
    script = repo_copy / "docker" / "install.sh"
    mutate(
        script,
        '    --geodata-only) langs_root=""; shift ;;',
        '    --probe-flag) langs_root=""; shift ;;\n    --geodata-only) langs_root=""; shift ;;',
    )
    result = run_checker(repo_copy, "check_shell.py")
    assert result.returncode == 1
    assert "--probe-flag" in result.stdout


def test_check_shell_detects_cjk_adjacent_variable(repo_copy: Path) -> None:
    """这次修复过两次的真实事故：$VAR 紧跟全角字符被并入变量名。"""
    script = repo_copy / "docker" / "apply-pattern.sh"
    original = script.read_text(encoding="utf-8")
    script.write_text(original.rstrip("\n") + '\necho "结果：$pattern（测试）"\n', encoding="utf-8")
    result = run_checker(repo_copy, "check_shell.py")
    assert result.returncode == 1
    assert "$pattern" in result.stdout


# --------------------------------------------------------------------------
# check_artifacts.py
# --------------------------------------------------------------------------


def _admin_dist(
    root: Path,
    *,
    dataset_rows: list[tuple[int, str, str]],
    admin1_rows: list[tuple[str, str]],
    admin2_rows: list[tuple[str, str]] | None = None,
    place_name_overrides: dict[tuple[int, str], str] | None = None,
) -> Path:
    """构造只含 admin 表的 dataset + geodata 制品，用于一致性护栏的负向控制。"""
    dist = root / "dist"
    dist.mkdir()
    with zipfile.ZipFile(dist / "immich-cn-geodata-admin2-default-v1.zip", "w") as archive:
        archive.writestr(
            "geodata/admin1CodesASCII.txt",
            "".join(f"{code}\t{name}\t{name}\t\n" for code, name in admin1_rows),
        )
        archive.writestr(
            "geodata/admin2Codes.txt",
            "".join(f"{code}\t{name}\t{name}\t\n" for code, name in (admin2_rows or [])),
        )

    database = dist / "_admin.sqlite"
    connection = sqlite3.connect(database)
    try:
        connection.execute("CREATE TABLE admin_areas (level INTEGER, code TEXT, name TEXT, PRIMARY KEY (level, code))")
        connection.execute(
            """
            CREATE TABLE places (
                geoname_id INTEGER PRIMARY KEY,
                country_code TEXT,
                admin1_code TEXT,
                admin2_code TEXT,
                admin3_code TEXT,
                admin4_code TEXT
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE place_names (
                geoname_id INTEGER PRIMARY KEY,
                admin1 TEXT,
                admin2 TEXT,
                admin3 TEXT,
                admin4 TEXT
            )
            """
        )
        connection.executemany("INSERT INTO admin_areas(level, code, name) VALUES (?, ?, ?)", dataset_rows)
        for geoname_id, (level, code, name) in enumerate(dataset_rows):
            parts = code.split(".")
            parts += [""] * (5 - len(parts))
            codes = (parts[1], parts[2], parts[3], parts[4])
            names = ["", "", "", ""]
            names[level - 1] = (place_name_overrides or {}).get((level, code), name)
            connection.execute(
                "INSERT INTO places VALUES (?, ?, ?, ?, ?, ?)",
                (geoname_id, parts[0], *codes),
            )
            connection.execute(
                "INSERT INTO place_names VALUES (?, ?, ?, ?, ?)",
                (geoname_id, *names),
            )
        connection.commit()
    finally:
        connection.close()
    with zipfile.ZipFile(dist / "immich-cn-dataset-sqlite-v1.zip", "w") as archive:
        archive.write(database, "immich-cn-dataset-v1.sqlite")
    return dist


def _write_admin_archive(
    path: Path,
    *,
    admin1_rows: list[tuple[str, str]],
    admin2_rows: list[tuple[str, str]],
) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "geodata/admin1CodesASCII.txt",
            "".join(f"{code}\t{name}\t{name}\t\n" for code, name in admin1_rows),
        )
        archive.writestr(
            "geodata/admin2Codes.txt",
            "".join(f"{code}\t{name}\t{name}\t\n" for code, name in admin2_rows),
        )


def test_check_artifacts_admin_area_consistency_passes_on_identical_tables(tmp_path: Path) -> None:
    dist = _admin_dist(
        tmp_path,
        dataset_rows=[(1, "CN.04", "江苏省"), (2, "CN.04.SZ", "苏州市")],
        admin1_rows=[("CN.04", "江苏省")],
        admin2_rows=[("CN.04.SZ", "苏州市")],
    )
    errors: list[str] = []
    check_artifacts.check_admin_area_consistency(dist, errors)
    assert errors == []


def test_check_artifacts_admin_area_consistency_allows_documented_hk_override(tmp_path: Path) -> None:
    """HK/MO 的 level-1 覆盖是刻意的：适配器写特别行政区，规范数据集保留推导名。"""
    dist = _admin_dist(
        tmp_path,
        dataset_rows=[(1, "HK.NYL", "香港"), (1, "MO.11875154", "澳门")],
        admin1_rows=[("HK.NYL", "香港特别行政区"), ("MO.11875154", "澳门特别行政区")],
    )
    errors: list[str] = []
    check_artifacts.check_admin_area_consistency(dist, errors)
    assert errors == []


def test_check_artifacts_admin_area_consistency_detects_lost_hk_override(tmp_path: Path) -> None:
    """覆盖被静默去掉时，两份制品会「恰好一致」，必须靠覆盖生效检查拦住。"""
    dist = _admin_dist(
        tmp_path,
        dataset_rows=[(1, "HK.NYL", "香港")],
        admin1_rows=[("HK.NYL", "香港")],
    )
    errors: list[str] = []
    check_artifacts.check_admin_area_consistency(dist, errors)
    assert any("覆盖未生效" in error for error in errors), errors


def test_check_artifacts_admin_area_consistency_detects_undocumented_drift(tmp_path: Path) -> None:
    """非 HK/MO 的名称不一致说明两份制品不同源，必须失败。"""
    dist = _admin_dist(
        tmp_path,
        dataset_rows=[(1, "CN.04", "江苏省"), (2, "CN.04.SZ", "苏州市")],
        admin1_rows=[("CN.04", "江苏")],
        admin2_rows=[("CN.04.SZ", "苏州市")],
    )
    errors: list[str] = []
    check_artifacts.check_admin_area_consistency(dist, errors)
    assert any("未记录差异" in error for error in errors), errors


def test_check_artifacts_admin_area_consistency_detects_full_variant_drift(tmp_path: Path) -> None:
    """full 适配器的 admin 表漂移也必须被发现，不能只核对 default。"""
    dist = _admin_dist(
        tmp_path,
        dataset_rows=[(1, "CN.04", "江苏省"), (2, "CN.04.SZ", "苏州市")],
        admin1_rows=[("CN.04", "江苏省")],
        admin2_rows=[("CN.04.SZ", "苏州市")],
    )
    _write_admin_archive(
        dist / "immich-cn-geodata-admin2-full-v1.zip",
        admin1_rows=[("CN.04", "江苏省")],
        admin2_rows=[("CN.04.SZ", "苏州")],
    )
    errors: list[str] = []
    check_artifacts.check_admin_area_consistency(dist, errors)
    assert any("full-v1.zip" in error and "未记录差异" in error for error in errors), errors


def test_check_artifacts_admin_area_consistency_detects_admin2_suffix_drift(tmp_path: Path) -> None:
    """规范表与适配器同步丢掉 admin2 后缀时，也必须识别为名称漂移。"""
    dist = _admin_dist(
        tmp_path,
        dataset_rows=[(1, "CN.04", "江苏省"), (2, "CN.25.3714", "德州")],
        admin1_rows=[("CN.04", "江苏省")],
        admin2_rows=[("CN.25.3714", "德州")],
        place_name_overrides={(2, "CN.25.3714"): "德州市"},
    )
    errors: list[str] = []
    check_artifacts.check_admin_area_consistency(dist, errors)
    assert any("CN.25.3714: name='德州' places=['德州市']" in error for error in errors), errors


def test_check_artifacts_admin_area_consistency_flags_empty_inventory(tmp_path: Path) -> None:
    """两侧都没有可比数据时不能算通过，否则护栏会变成恒真。"""
    dist = _admin_dist(tmp_path, dataset_rows=[], admin1_rows=[])
    errors: list[str] = []
    check_artifacts.check_admin_area_consistency(dist, errors)
    assert any("护栏可能已失效" in error for error in errors), errors


def _make_dist(root: Path) -> Path:
    dist = root / "dist"
    dist.mkdir()
    # 行政代码要与下面的 adminN 表一致：适配器自洽检查会核对 cities500 引用的代码能否解析。
    fields = ["x"] * 19
    fields[0] = "1"
    fields[4] = "48.8566"
    fields[5] = "2.3522"
    fields[6] = "P"
    fields[7] = "PPL"
    fields[8] = "CN"
    fields[10] = "22"
    fields[11] = "11876380"
    fields[12] = ""
    fields[13] = ""
    fields[14] = "1"
    lines = "\t".join(fields) + "\n"
    geodata_default = dist / "immich-cn-geodata-admin2-default-v1.zip"
    geodata_full = dist / "immich-cn-geodata-admin2-full-v1.zip"
    admin_entries = {"admin1": 1, "admin2": 1, "admin3": 0, "admin4": 0}
    stats = {"outputPlaces": 1, "adminEntries": admin_entries}
    generated_at = "2026-12-20T19:02:39+08:00"
    for name in (geodata_default.name, geodata_full.name):
        with zipfile.ZipFile(dist / name, "w") as archive:
            archive.writestr("geodata/cities500.txt", lines)
            archive.writestr(
                "geodata/build-info.json",
                json.dumps(
                    {
                        "variant": {
                            "pattern": "{admin_2}",
                            "full": name == geodata_full.name,
                            "minPopulation": 100,
                        },
                        "generatedAt": generated_at,
                        "stats": stats,
                    }
                ),
            )
            archive.writestr("geodata/NOTICE.txt", "GeoNames CC BY 4.0\n")
            archive.writestr("geodata/admin1CodesASCII.txt", "CN.22\t北京市\t北京市\t1816670\n")
            archive.writestr("geodata/admin2Codes.txt", "CN.22.11876380\t北京市\t北京市\t11876380\n")
    patterns = dist / "immich-cn-patterns-tsv-v1.gz"
    with gzip.open(patterns, "wt", encoding="utf-8") as handle:
        handle.write("geoname_id\t{admin_2}\n1\t测试\n")
    i18n = dist / "immich-cn-i18n-json-v1.zip"
    with zipfile.ZipFile(i18n, "w") as archive:
        archive.writestr("LICENSE", "MIT License\nCopyright\n")
        archive.writestr("langs/en.json", '{"locale": "en", "countries": {}}\n')

    database = dist / "_dataset.sqlite"
    connection = sqlite3.connect(database)
    try:
        connection.executescript(
            """
            CREATE TABLE dataset_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE sources (name TEXT PRIMARY KEY, url TEXT, sha256 TEXT, size_bytes INTEGER);
            CREATE TABLE countries (code TEXT PRIMARY KEY, name TEXT, iso3 TEXT, iso_numeric TEXT, geoname_id INTEGER);
            CREATE TABLE admin_areas (level INTEGER, code TEXT, name TEXT, PRIMARY KEY (level, code));
            CREATE TABLE places (
                geoname_id INTEGER PRIMARY KEY,
                country_code TEXT,
                latitude REAL,
                longitude REAL,
                feature_class TEXT,
                feature_code TEXT,
                population INTEGER,
                admin1_code TEXT,
                admin2_code TEXT,
                admin3_code TEXT,
                admin4_code TEXT,
                in_default INTEGER
            );
            CREATE TABLE place_names (
                geoname_id INTEGER PRIMARY KEY REFERENCES places(geoname_id),
                admin1 TEXT,
                admin2 TEXT,
                admin3 TEXT,
                admin4 TEXT
            );
            INSERT INTO dataset_meta(key, value) VALUES
                ('format', 'immich-cn.dataset/1'),
                ('schemaVersion', '1'),
                ('placeCount', '1');
            INSERT INTO sources(name, url, sha256, size_bytes) VALUES
                ('cities500', 'https://example.com/cities500.zip', 'abc', 1);
            INSERT INTO countries(code, name) VALUES ('CN', '中国');
            INSERT INTO places VALUES (1, 'CN', 48.8566, 2.3522, 'P', 'PPL', 1, '22', '11876380', '', '', 1);
            INSERT INTO place_names VALUES (1, '北京市', '北京市', '', '');
            INSERT INTO admin_areas(level, code, name) VALUES
                (1, 'CN.22', '北京市'),
                (2, 'CN.22.11876380', '北京市');
            """
        )
        connection.commit()
    finally:
        connection.close()
    dataset = dist / "immich-cn-dataset-sqlite-v1.zip"
    with zipfile.ZipFile(dataset, "w") as archive:
        archive.write(database, "immich-cn-dataset-v1.sqlite")
        archive.writestr(
            "schema.json",
            json.dumps({"format": "immich-cn.dataset/1", "schemaVersion": 1}),
        )
        archive.writestr("NOTICE.txt", "GeoNames CC BY 4.0\n")
        archive.writestr("README.txt", "canonical dataset\n")
    database.unlink()

    def asset(path: Path, kind: str) -> dict[str, object]:
        return {
            "file": path.name,
            "kind": kind,
            "sizeBytes": path.stat().st_size,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        }

    artifact_spec = [
        {
            "id": "immich-cn.geodata.admin2.default.v1",
            "pattern": "{admin_2}",
            "file": geodata_default.name,
            "canonicalFile": "immich-cn-geodata-admin2-default-v1.zip",
            "profile": "admin2",
            "full": False,
            "scope": "default",
            "schemaVersion": 1,
            "sizeBytes": geodata_default.stat().st_size,
            "sha256": hashlib.sha256(geodata_default.read_bytes()).hexdigest(),
        },
        {
            "id": "immich-cn.geodata.admin2.full.v1",
            "pattern": "{admin_2}",
            "file": geodata_full.name,
            "canonicalFile": "immich-cn-geodata-admin2-full-v1.zip",
            "profile": "admin2",
            "full": True,
            "scope": "full",
            "schemaVersion": 1,
            "sizeBytes": geodata_full.stat().st_size,
            "sha256": hashlib.sha256(geodata_full.read_bytes()).hexdigest(),
        },
    ]
    manifest_path = dist / "immich-cn-manifest-json-v1.json"
    dataset_asset = asset(dataset, "dataset")
    assets = [
        asset(geodata_default, "geodata"),
        asset(geodata_full, "geodata"),
        asset(patterns, "patterns"),
        asset(i18n, "i18n"),
        dataset_asset,
    ]
    manifest_path.write_text(
        json.dumps(
            {
                "artifactSpecVersion": 4,
                "generatedAt": generated_at,
                "config": {"minPopulation": 100},
                "artifacts": artifact_spec,
                "assets": assets,
                "patternsTable": patterns.name,
                "dataset": {
                    "file": dataset.name,
                    "format": "immich-cn.dataset/1",
                    "schemaVersion": 1,
                    "sizeBytes": dataset_asset["sizeBytes"],
                    "sha256": dataset_asset["sha256"],
                },
                "adminEntries": admin_entries,
                "stats": stats,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    checksums = [*assets, asset(manifest_path, "manifest")]
    (dist / "immich-cn-checksums-sha256-v1.txt").write_text(
        "".join(f"{item['sha256']}  {item['file']}\n" for item in checksums),
        encoding="utf-8",
    )
    return dist


def test_check_artifacts_passes_on_minimal_dist(tmp_path: Path) -> None:
    dist = _make_dist(tmp_path)
    result = run_checker(tmp_path, "check_artifacts.py", str(dist))
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("scope", ["default", "full"])
def test_check_artifacts_rejects_geodata_row_count_drift(tmp_path: Path, scope: str) -> None:
    """适配器 cities500 行数必须与规范数据集的 default/full 口径一致。"""
    dist = _make_dist(tmp_path)
    geodata = dist / f"immich-cn-geodata-admin2-{scope}-v1.zip"
    replacement = tmp_path / "rewritten.zip"
    with zipfile.ZipFile(geodata) as source, zipfile.ZipFile(replacement, "w") as target:
        for info in source.infolist():
            data = source.read(info.filename)
            if info.filename == "geodata/cities500.txt":
                data += data
            target.writestr(info, data)
    geodata.write_bytes(replacement.read_bytes())

    errors: list[str] = []
    check_artifacts.check_zips(dist, errors)
    assert any(f"cities500.txt 行数与规范数据集 {scope} 口径不一致" in error for error in errors), errors


@pytest.mark.parametrize("scope", ["default", "full"])
def test_check_artifacts_rejects_geodata_geoname_id_drift(tmp_path: Path, scope: str) -> None:
    """适配器行数不变时，geoname_id 内容仍必须与规范数据集一致。"""
    dist = _make_dist(tmp_path)
    geodata = dist / f"immich-cn-geodata-admin2-{scope}-v1.zip"
    replacement = tmp_path / "rewritten.zip"
    with zipfile.ZipFile(geodata) as source, zipfile.ZipFile(replacement, "w") as target:
        for info in source.infolist():
            data = source.read(info.filename)
            if info.filename == "geodata/cities500.txt":
                fields = data.rstrip(b"\n").split(b"\t")
                fields[0] = b"2"
                data = b"\t".join(fields) + b"\n"
            target.writestr(info, data)
    geodata.write_bytes(replacement.read_bytes())

    errors: list[str] = []
    check_artifacts.check_zips(dist, errors)
    assert any(f"cities500.txt 的 geoname_id 指纹与规范数据集 {scope} 口径不一致" in error for error in errors), errors


@pytest.mark.parametrize("scope", ["default", "full"])
def test_check_artifacts_rejects_geodata_content_drift(tmp_path: Path, scope: str) -> None:
    """同 ID 的坐标等稳定字段被替换时也必须失败。"""
    dist = _make_dist(tmp_path)
    geodata = dist / f"immich-cn-geodata-admin2-{scope}-v1.zip"
    replacement = tmp_path / "rewritten.zip"
    with zipfile.ZipFile(geodata) as source, zipfile.ZipFile(replacement, "w") as target:
        for info in source.infolist():
            data = source.read(info.filename)
            if info.filename == "geodata/cities500.txt":
                fields = data.rstrip(b"\n").split(b"\t")
                fields[4] = b"48.8567"
                data = b"\t".join(fields) + b"\n"
            target.writestr(info, data)
    geodata.write_bytes(replacement.read_bytes())

    errors: list[str] = []
    check_artifacts.check_zips(dist, errors)
    assert any(f"cities500.txt 的内容指纹与规范数据集 {scope} 口径不一致" in error for error in errors), errors


def test_check_artifacts_rejects_artifact_pattern_profile_drift(tmp_path: Path) -> None:
    """清单 pattern 与稳定 profile 是同一展示粒度的两处投影，漂移必须失败。"""
    dist = _make_dist(tmp_path)
    manifest_path = dist / "immich-cn-manifest-json-v1.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["artifacts"][0]["pattern"] = "{admin_3}"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    errors: list[str] = []
    check_artifacts.check_manifest(dist, errors)
    assert any("pattern" in error and "profile" in error for error in errors), errors


def test_check_artifacts_rejects_build_info_pattern_drift(tmp_path: Path) -> None:
    """包内 build-info 的展示粒度必须与清单登记一致。"""
    dist = _make_dist(tmp_path)
    geodata = dist / "immich-cn-geodata-admin2-default-v1.zip"
    replacement = tmp_path / "rewritten-build-info.zip"
    with zipfile.ZipFile(geodata) as source, zipfile.ZipFile(replacement, "w") as target:
        for info in source.infolist():
            data = source.read(info.filename)
            if info.filename == "geodata/build-info.json":
                build_info = json.loads(data)
                build_info["variant"]["pattern"] = "{admin_3}"
                data = json.dumps(build_info).encode("utf-8")
            target.writestr(info, data)
    geodata.write_bytes(replacement.read_bytes())

    errors: list[str] = []
    check_artifacts.check_published_stats(dist, errors)
    assert any("build-info.json" in error and "pattern" in error for error in errors), errors


def test_check_artifacts_rejects_artifact_scope_projection_drift(tmp_path: Path) -> None:
    """manifest 的 scope、full、ID 与规范文件名必须来自同一套投影。"""
    dist = _make_dist(tmp_path)
    manifest_path = dist / "immich-cn-manifest-json-v1.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["artifacts"][0]["scope"] = "full"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    errors: list[str] = []
    check_artifacts.check_manifest(dist, errors)
    assert any("scope" in error and "full" in error for error in errors), errors


def test_check_artifacts_rejects_artifact_schema_projection_drift(tmp_path: Path) -> None:
    """artifact schemaVersion 必须与稳定 ID、规范文件名闭环。"""
    dist = _make_dist(tmp_path)
    manifest_path = dist / "immich-cn-manifest-json-v1.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["artifacts"][0]["schemaVersion"] = 2
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    errors: list[str] = []
    check_artifacts.check_manifest(dist, errors)
    assert any("schemaVersion" in error for error in errors), errors


def test_check_artifacts_rejects_build_info_full_drift(tmp_path: Path) -> None:
    """包内 build-info 的 default/full 范围必须与清单登记一致。"""
    dist = _make_dist(tmp_path)
    geodata = dist / "immich-cn-geodata-admin2-default-v1.zip"
    replacement = tmp_path / "rewritten-build-info.zip"
    with zipfile.ZipFile(geodata) as source, zipfile.ZipFile(replacement, "w") as target:
        for info in source.infolist():
            data = source.read(info.filename)
            if info.filename == "geodata/build-info.json":
                build_info = json.loads(data)
                build_info["variant"]["full"] = True
                data = json.dumps(build_info).encode("utf-8")
            target.writestr(info, data)
    geodata.write_bytes(replacement.read_bytes())

    errors: list[str] = []
    check_artifacts.check_published_stats(dist, errors)
    assert any("build-info.json" in error and "full" in error for error in errors), errors


def test_check_artifacts_rejects_build_info_min_population_drift(tmp_path: Path) -> None:
    """包内 build-info 的人口阈值必须与清单 config 一致。"""
    dist = _make_dist(tmp_path)
    geodata = dist / "immich-cn-geodata-admin2-default-v1.zip"
    replacement = tmp_path / "rewritten-build-info.zip"
    with zipfile.ZipFile(geodata) as source, zipfile.ZipFile(replacement, "w") as target:
        for info in source.infolist():
            data = source.read(info.filename)
            if info.filename == "geodata/build-info.json":
                build_info = json.loads(data)
                build_info["variant"]["minPopulation"] = 101
                data = json.dumps(build_info).encode("utf-8")
            target.writestr(info, data)
    geodata.write_bytes(replacement.read_bytes())

    errors: list[str] = []
    check_artifacts.check_published_stats(dist, errors)
    assert any("build-info.json" in error and "minPopulation" in error for error in errors), errors


def test_check_artifacts_rejects_build_info_generated_at_drift(tmp_path: Path) -> None:
    """包内 build-info 的生成时间必须与清单顶层 generatedAt 一致。"""
    dist = _make_dist(tmp_path)
    geodata = dist / "immich-cn-geodata-admin2-default-v1.zip"
    replacement = tmp_path / "rewritten-build-info.zip"
    with zipfile.ZipFile(geodata) as source, zipfile.ZipFile(replacement, "w") as target:
        for info in source.infolist():
            data = source.read(info.filename)
            if info.filename == "geodata/build-info.json":
                build_info = json.loads(data)
                build_info["generatedAt"] = "2026-12-21T00:00:00+08:00"
                data = json.dumps(build_info).encode("utf-8")
            target.writestr(info, data)
    geodata.write_bytes(replacement.read_bytes())

    errors: list[str] = []
    check_artifacts.check_published_stats(dist, errors)
    assert any("build-info.json" in error and "generatedAt" in error for error in errors), errors


def test_check_artifacts_rejects_unregistered_dist_files(tmp_path: Path) -> None:
    """dist 里的历史残留会被 dist/* 一起发布，必须被拦下。"""
    dist = _make_dist(tmp_path)
    (dist / "geodata_admin_2.zip").write_bytes(b"legacy leftover")
    result = run_checker(tmp_path, "check_artifacts.py", str(dist))
    assert result.returncode == 1
    assert "未登记的残留文件" in result.stdout


def test_check_artifacts_detects_tampered_zip(tmp_path: Path) -> None:
    dist = _make_dist(tmp_path)
    target = dist / "immich-cn-patterns-tsv-v1.gz"  # 非 zip 制品：只有哈希层能发现
    original = target.read_bytes()
    # 同尺寸篡改：只翻转一个字节，确保"尺寸检查发现不了"
    middle = len(original) // 2
    tampered = bytearray(original)
    tampered[middle] ^= 0xFF
    target.write_bytes(bytes(tampered))
    assert target.stat().st_size == len(original)
    result = run_checker(tmp_path, "check_artifacts.py", str(dist))
    assert result.returncode == 1
    assert "immich-cn-patterns-tsv-v1.gz" in result.stdout


def test_check_artifacts_manifest_hash_layer(tmp_path: Path) -> None:
    """直接验证 manifest 哈希层：把它削弱后本用例必须失败。"""
    dist = _make_dist(tmp_path)
    target = dist / "immich-cn-patterns-tsv-v1.gz"
    data = bytearray(target.read_bytes())
    data[len(data) // 2] ^= 0xFF
    target.write_bytes(bytes(data))
    errors: list[str] = []
    check_artifacts.check_manifest(dist, errors)
    assert any("immich-cn-patterns-tsv-v1.gz" in error for error in errors), errors


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("format", "immich-cn.dataset/2"),
        ("schemaVersion", 2),
        ("sizeBytes", 1),
        ("sha256", "0" * 64),
    ],
)
def test_check_artifacts_rejects_dataset_metadata_drift(tmp_path: Path, field: str, value: object) -> None:
    """manifest.dataset 与数据集文件是同一事实的两处投影，任一字段漂移都必须失败。"""
    dist = _make_dist(tmp_path)
    manifest_path = dist / "immich-cn-manifest-json-v1.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["dataset"][field] = value
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    errors: list[str] = []
    check_artifacts.check_manifest(dist, errors)
    assert any("dataset" in error and field in error for error in errors), errors


def test_check_artifacts_reports_malformed_manifest_size(tmp_path: Path) -> None:
    """manifest 字段类型错误应形成校验错误，而不是让脚本抛栈。"""
    dist = _make_dist(tmp_path)
    manifest_path = dist / "immich-cn-manifest-json-v1.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["artifacts"][0]["sizeBytes"] = "not-an-integer"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    errors: list[str] = []
    check_artifacts.check_manifest(dist, errors)
    assert any("sizeBytes 不是整数" in error for error in errors), errors


def test_check_artifacts_manifest_assets_cover_artifacts(tmp_path: Path) -> None:
    """artifacts 中登记的变体必须同时出现在 assets 清单中。"""
    dist = _make_dist(tmp_path)
    manifest_path = dist / "immich-cn-manifest-json-v1.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["assets"] = [
        asset for asset in manifest["assets"] if asset["file"] != "immich-cn-geodata-admin2-default-v1.zip"
    ]
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    errors: list[str] = []
    check_artifacts.check_manifest(dist, errors)
    assert any("artifacts 未出现在 assets" in error for error in errors), errors


def test_check_artifacts_rejects_admin_entries_drift(tmp_path: Path) -> None:
    """顶层 adminEntries 与 stats.adminEntries 是同一事实的两处投影，漂移必须失败。"""
    dist = _make_dist(tmp_path)
    manifest_path = dist / "immich-cn-manifest-json-v1.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["adminEntries"]["admin1"] = 2
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    errors: list[str] = []
    check_artifacts.check_manifest(dist, errors)
    assert any("adminEntries" in error for error in errors), errors


def test_check_artifacts_manifest_stats_must_match_geodata(tmp_path: Path) -> None:
    """manifest 与 geodata/build-info.json 的统计口径不一致时必须失败。"""
    dist = _make_dist(tmp_path)
    manifest_path = dist / "immich-cn-manifest-json-v1.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["stats"] = {"outputPlaces": 2, "perCountry": {"CN": 2}}
    geodata = dist / "immich-cn-geodata-admin2-default-v1.zip"
    with zipfile.ZipFile(geodata, "a") as archive, warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        archive.writestr(
            "geodata/build-info.json",
            json.dumps({"stats": {"outputPlaces": 1, "perCountry": {"CN": 1}}}),
        )
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    errors: list[str] = []
    check_artifacts.check_manifest(dist, errors)
    assert not any("outputPlaces" in error for error in errors), errors
    check_artifacts.check_published_stats(dist, errors)
    assert any("outputPlaces" in error for error in errors), errors


def test_check_artifacts_rejects_missing_manifest_stats(tmp_path: Path) -> None:
    """stats 是发布契约字段，缺失时不能因为无法读取 build-info 而静默通过。"""
    manifest = tmp_path / check_artifacts.MANIFEST_FILE
    manifest.write_text(json.dumps({"assets": []}), encoding="utf-8")

    errors: list[str] = []
    check_artifacts.check_published_stats(tmp_path, errors)
    assert any("stats" in error for error in errors), errors


def test_check_artifacts_checksums_layer(tmp_path: Path) -> None:
    """直接验证 immich-cn-checksums-sha256-v1.txt 层：把它削弱后本用例必须失败。"""
    dist = _make_dist(tmp_path)
    target = dist / "immich-cn-patterns-tsv-v1.gz"
    data = bytearray(target.read_bytes())
    data[len(data) // 2] ^= 0xFF
    target.write_bytes(bytes(data))
    errors: list[str] = []
    check_artifacts.check_checksums(dist, errors)
    assert any("immich-cn-patterns-tsv-v1.gz" in error for error in errors), errors


def test_check_artifacts_reports_malformed_checksum_line(tmp_path: Path) -> None:
    """校验和行的格式错误应被明确报告，不能尝试读取目录或抛栈。"""
    dist = _make_dist(tmp_path)
    (dist / check_artifacts.CHECKSUMS_FILE).write_text("deadbeef\n", encoding="utf-8")

    errors: list[str] = []
    check_artifacts.check_checksums(dist, errors)
    assert any("格式错误的条目" in error for error in errors), errors


def test_check_artifacts_checksums_require_manifest_coverage(tmp_path: Path) -> None:
    """checksum 清单漏掉 manifest asset 时必须失败，不能只校验已列出的条目。"""
    dist = _make_dist(tmp_path)
    checksums = dist / "immich-cn-checksums-sha256-v1.txt"
    lines = [
        line
        for line in checksums.read_text(encoding="utf-8").splitlines()
        if not line.endswith("  immich-cn-patterns-tsv-v1.gz")
    ]
    checksums.write_text("\n".join(lines) + "\n", encoding="utf-8")

    errors: list[str] = []
    check_artifacts.check_checksums(dist, errors)
    assert any("未覆盖 manifest assets" in error for error in errors), errors


def test_check_artifacts_requires_admin_codes_to_resolve(tmp_path: Path) -> None:
    """适配器 cities500 引用的行政代码必须在同一份制品的 adminN 表里解析到名称。"""
    dist = tmp_path / "dist"
    dist.mkdir()

    def write_geodata(*, with_admin2: bool) -> None:
        fields = [""] * 19
        fields[0] = "1"
        fields[8] = "CN"
        fields[10] = "22"
        fields[11] = "11876380"
        with zipfile.ZipFile(dist / "immich-cn-geodata-admin2-default-v1.zip", "w") as archive:
            archive.writestr("geodata/cities500.txt", "\t".join(fields) + "\n")
            archive.writestr("geodata/admin1CodesASCII.txt", "CN.22\t北京市\t北京市\t1816670\n")
            archive.writestr(
                "geodata/admin2Codes.txt",
                "CN.22.11876380\t北京市\t北京市\t11876380\n" if with_admin2 else "",
            )

    write_geodata(with_admin2=True)
    errors: list[str] = []
    check_artifacts.check_admin_code_resolution(dist, errors)
    assert errors == []

    write_geodata(with_admin2=False)
    errors = []
    check_artifacts.check_admin_code_resolution(dist, errors)
    assert any("无法解析" in error for error in errors), errors


def test_check_artifacts_requires_admin_codes_to_resolve_in_full_variant(tmp_path: Path) -> None:
    """full 适配器引用无法解析的行政代码也必须失败。"""
    dist = tmp_path / "dist"
    dist.mkdir()
    fields = [""] * 19
    fields[0] = "1"
    fields[8] = "CN"
    fields[10] = "22"
    fields[11] = "11876380"
    entry = "\t".join(fields) + "\n"
    with zipfile.ZipFile(dist / "immich-cn-geodata-admin2-default-v1.zip", "w") as archive:
        archive.writestr("geodata/cities500.txt", entry)
        archive.writestr("geodata/admin1CodesASCII.txt", "CN.22\t北京市\t北京市\t1816670\n")
        archive.writestr("geodata/admin2Codes.txt", "CN.22.11876380\t北京市\t北京市\t11876380\n")
    with zipfile.ZipFile(dist / "immich-cn-geodata-admin2-full-v1.zip", "w") as archive:
        archive.writestr("geodata/cities500.txt", entry)
        archive.writestr("geodata/admin1CodesASCII.txt", "CN.22\t北京市\t北京市\t1816670\n")
        archive.writestr("geodata/admin2Codes.txt", "")

    errors: list[str] = []
    check_artifacts.check_admin_code_resolution(dist, errors)
    assert any("full-v1.zip" in error and "无法解析" in error for error in errors), errors


@pytest.mark.parametrize("table", ["countries", "admin_areas"])
def test_check_artifacts_rejects_empty_dataset_table(tmp_path: Path, table: str) -> None:
    """规范数据集的核心表为空时必须失败：countries 空会让国家名全为 NULL。"""
    dist = _make_dist(tmp_path)
    dataset = dist / "immich-cn-dataset-sqlite-v1.zip"
    database = tmp_path / "patched.sqlite"
    with zipfile.ZipFile(dataset) as archive:
        database.write_bytes(archive.read("immich-cn-dataset-v1.sqlite"))
    statements = {
        "countries": "DELETE FROM countries",
        "admin_areas": "DELETE FROM admin_areas",
    }
    connection = sqlite3.connect(database)
    try:
        connection.execute(statements[table])
        connection.commit()
    finally:
        connection.close()
    with zipfile.ZipFile(dataset, "w") as archive:
        archive.write(database, "immich-cn-dataset-v1.sqlite")
        archive.writestr("schema.json", json.dumps({"format": "immich-cn.dataset/1", "schemaVersion": 1}))
        archive.writestr("NOTICE.txt", "GeoNames CC BY 4.0\n")
        archive.writestr("README.txt", "canonical dataset\n")

    errors: list[str] = []
    check_artifacts.check_dataset(dist, errors)
    assert any(f"{table} 表为空" in error for error in errors), errors


def test_check_artifacts_rejects_dataset_place_count_drift(tmp_path: Path) -> None:
    """manifest、dataset_meta 与 places 表必须声明同一发布数量。"""
    dist = _make_dist(tmp_path)
    dataset = dist / "immich-cn-dataset-sqlite-v1.zip"
    database = tmp_path / "patched.sqlite"
    with zipfile.ZipFile(dataset) as archive:
        database.write_bytes(archive.read("immich-cn-dataset-v1.sqlite"))
    connection = sqlite3.connect(database)
    try:
        connection.execute("UPDATE dataset_meta SET value = '2' WHERE key = 'placeCount'")
        connection.commit()
    finally:
        connection.close()
    with zipfile.ZipFile(dataset, "w") as archive:
        archive.write(database, "immich-cn-dataset-v1.sqlite")
        archive.writestr("schema.json", json.dumps({"format": "immich-cn.dataset/1", "schemaVersion": 1}))
        archive.writestr("NOTICE.txt", "GeoNames CC BY 4.0\n")
        archive.writestr("README.txt", "canonical dataset\n")

    manifest = dist / "immich-cn-manifest-json-v1.json"
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    payload["stats"]["outputPlaces"] = 2
    manifest.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    errors: list[str] = []
    check_artifacts.check_dataset(dist, errors)
    assert any("dataset_meta.placeCount" in error for error in errors), errors
    assert any("manifest.stats.outputPlaces" in error for error in errors), errors


def test_check_artifacts_rejects_unlinked_place_names(tmp_path: Path) -> None:
    """places 与 place_names 数量相同时，仍必须逐个 geoname_id 一一对应。"""
    dist = _make_dist(tmp_path)
    dataset = dist / "immich-cn-dataset-sqlite-v1.zip"
    database = tmp_path / "patched.sqlite"
    with zipfile.ZipFile(dataset) as archive:
        database.write_bytes(archive.read("immich-cn-dataset-v1.sqlite"))
    connection = sqlite3.connect(database)
    try:
        connection.execute("UPDATE place_names SET geoname_id = 2 WHERE geoname_id = 1")
        connection.commit()
    finally:
        connection.close()
    with zipfile.ZipFile(dataset, "w") as archive:
        archive.write(database, "immich-cn-dataset-v1.sqlite")
        archive.writestr("schema.json", json.dumps({"format": "immich-cn.dataset/1", "schemaVersion": 1}))
        archive.writestr("NOTICE.txt", "GeoNames CC BY 4.0\n")
        archive.writestr("README.txt", "canonical dataset\n")

    errors: list[str] = []
    check_artifacts.check_dataset(dist, errors)
    assert any("place_names" in error and "places" in error for error in errors), errors


def test_check_artifacts_rejects_zip_path_traversal(tmp_path: Path) -> None:
    dist = _make_dist(tmp_path)
    with zipfile.ZipFile(dist / "immich-cn-geodata-admin2-default-v1.zip", "a") as archive:
        archive.writestr("../escape.txt", "escape")

    errors: list[str] = []
    check_artifacts.check_zips(dist, errors)
    assert any("路径越界" in error for error in errors), errors


def test_check_artifacts_rejects_zip_symlink(tmp_path: Path) -> None:
    dist = _make_dist(tmp_path)
    with zipfile.ZipFile(dist / "immich-cn-geodata-admin2-default-v1.zip", "a") as archive:
        info = zipfile.ZipInfo("geodata/link")
        info.external_attr = 0o120777 << 16
        archive.writestr(info, "../escape.txt")

    errors: list[str] = []
    check_artifacts.check_zips(dist, errors)
    assert any("符号链接" in error for error in errors), errors


def test_check_artifacts_rejects_zip_duplicate_member(tmp_path: Path) -> None:
    """同名重复成员会让校验看到的内容与实际解压结果不一致。"""
    dist = _make_dist(tmp_path)
    # zipfile 写入重复成员时会自己发 UserWarning；这里刻意构造坏归档，先屏蔽该告警。
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        with zipfile.ZipFile(dist / "immich-cn-geodata-admin2-default-v1.zip", "a") as archive:
            archive.writestr("geodata/cities500.txt", "second\n")

    errors: list[str] = []
    check_artifacts.check_zips(dist, errors)
    assert any("同名重复归档成员" in error for error in errors), errors


def test_check_artifacts_sha256_cache_invalidates_on_change(tmp_path: Path) -> None:
    """摘要缓存必须随文件变化失效，否则改掉制品后仍会拿到旧摘要而假通过。"""
    target = tmp_path / "a.bin"
    target.write_bytes(b"aaaa")
    first = check_artifacts.sha256_file(target)
    assert check_artifacts.sha256_file(target) == first  # 第二次命中缓存

    target.write_bytes(b"bbbbbb")  # 长度变化 -> 缓存键失效
    assert check_artifacts.sha256_file(target) != first

    same_size = tmp_path / "b.bin"
    same_size.write_bytes(b"aaaa")
    before = check_artifacts.sha256_file(same_size)
    stat_result = same_size.stat()
    same_size.write_bytes(b"bbbb")  # 同长度，只改内容
    os.utime(same_size, ns=(stat_result.st_atime_ns, stat_result.st_mtime_ns))
    assert check_artifacts.sha256_file(same_size) != before


def test_check_artifacts_rejects_zip_compression_bomb(tmp_path: Path) -> None:
    dist = _make_dist(tmp_path)
    with zipfile.ZipFile(dist / "immich-cn-geodata-admin2-default-v1.zip", "a") as archive:
        archive.writestr(
            "geodata/bomb.bin",
            b"\0" * (2 * 1024 * 1024),
            compress_type=zipfile.ZIP_DEFLATED,
        )

    errors: list[str] = []
    check_artifacts.check_zips(dist, errors)
    assert any("压缩比" in error for error in errors), errors


def test_check_artifacts_zip_budget_boundaries_are_exclusive(monkeypatch: pytest.MonkeyPatch) -> None:
    """阈值本身允许，超过 1 个单位才失败，避免边界语义漂移。"""

    class _Info:
        def __init__(self, filename: str, size: int, compressed: int) -> None:
            self.filename = filename
            self.file_size = size
            self.compress_size = compressed

        def is_dir(self) -> bool:
            return False

    class _Archive:
        def __init__(self, entries: list[_Info]) -> None:
            self._entries = entries

        def infolist(self) -> list[_Info]:
            return self._entries

    monkeypatch.setattr(check_artifacts, "MAX_ENTRY_UNCOMPRESSED_BYTES", 1000)
    monkeypatch.setattr(check_artifacts, "MAX_COMPRESSION_RATIO", 4)
    monkeypatch.setattr(check_artifacts, "MAX_ARCHIVE_UNCOMPRESSED_BYTES", 1000)
    path = Path("budget.zip")

    errors: list[str] = []
    check_artifacts.check_zip_budget(path, _Archive([_Info("exact", 1000, 250)]), errors)
    assert errors == []

    errors = []
    check_artifacts.check_zip_budget(path, _Archive([_Info("entry-over", 1001, 250)]), errors)
    assert any("解压后超过" in error for error in errors), errors

    errors = []
    check_artifacts.check_zip_budget(path, _Archive([_Info("ratio-over", 100, 20)]), errors)
    assert any("压缩比" in error for error in errors), errors

    errors = []
    check_artifacts.check_zip_budget(path, _Archive([_Info("a", 600, 150), _Info("b", 401, 101)]), errors)
    assert any("解压总量" in error for error in errors), errors

    errors = []
    check_artifacts.check_zip_budget(path, _Archive([_Info("a", 600, 150), _Info("b", 400, 100)]), errors)
    assert errors == []


def test_check_artifacts_rejects_archive_uncompressed_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dist = _make_dist(tmp_path)
    monkeypatch.setattr(check_artifacts, "MAX_ARCHIVE_UNCOMPRESSED_BYTES", 1024)
    with zipfile.ZipFile(dist / "immich-cn-geodata-admin2-default-v1.zip", "a") as archive:
        archive.writestr("geodata/large.bin", b"\0" * 2048)

    errors: list[str] = []
    check_artifacts.check_zips(dist, errors)
    assert any("解压总量" in error for error in errors), errors


def test_check_artifacts_rejects_oversized_i18n_language_pack(tmp_path: Path) -> None:
    """语言包必须被裁剪：2026-10-06 的发布里曾含 73 个语言文件。"""
    dist = _make_dist(tmp_path)
    with zipfile.ZipFile(dist / "immich-cn-i18n-json-v1.zip", "w") as archive:
        archive.writestr("LICENSE", "MIT License\nCopyright\n")
        archive.writestr("langs/en.json", '{"locale": "en", "countries": {}}\n')
        archive.writestr("langs/zh.json", '{"locale": "zh", "countries": {}}\n')

    errors: list[str] = []
    check_artifacts.check_zips(dist, errors)
    assert any("非必需语言文件" in error for error in errors), errors


def test_check_artifacts_requires_i18n_en_json(tmp_path: Path) -> None:
    """只放 LICENSE 不算合格语言包：旧版 Immich 读的是 langs/en.json。"""
    dist = _make_dist(tmp_path)
    with zipfile.ZipFile(dist / "immich-cn-i18n-json-v1.zip", "w") as archive:
        archive.writestr("LICENSE", "MIT License\nCopyright\n")

    errors: list[str] = []
    check_artifacts.check_zips(dist, errors)
    assert any("缺少 langs/en.json" in error for error in errors), errors


def test_check_artifacts_requires_i18n_license(tmp_path: Path) -> None:
    dist = _make_dist(tmp_path)
    with zipfile.ZipFile(dist / "immich-cn-i18n-json-v1.zip", "w") as archive:
        archive.writestr("langs/en.json", "{}")

    errors: list[str] = []
    check_artifacts.check_zips(dist, errors)
    assert any("缺少可读的 LICENSE" in error for error in errors), errors


def test_check_artifacts_requires_geodata_attribution(tmp_path: Path) -> None:
    dist = _make_dist(tmp_path)
    with zipfile.ZipFile(dist / "immich-cn-geodata-admin2-default-v1.zip", "w") as archive:
        archive.writestr("geodata/cities500.txt", "\t".join(["1"] + ["x"] * 18) + "\n")

    errors: list[str] = []
    check_artifacts.check_zips(dist, errors)
    assert any("geodata/NOTICE.txt" in error for error in errors), errors


def test_check_artifacts_reports_corrupt_zip_without_traceback(tmp_path: Path) -> None:
    """损坏的 zip 必须以校验错误呈现，而不是抛栈崩掉。"""
    dist = _make_dist(tmp_path)
    (dist / "immich-cn-geodata-admin2-default-v1.zip").write_bytes(b"this is not a zip file")
    result = run_checker(tmp_path, "check_artifacts.py", str(dist))
    assert result.returncode == 1
    assert "无法作为 zip 读取" in result.stdout
    assert "Traceback" not in result.stderr


def test_check_artifacts_rejects_dataset_schema_drift(tmp_path: Path) -> None:
    dist = _make_dist(tmp_path)
    target = dist / "immich-cn-dataset-sqlite-v1.zip"
    with zipfile.ZipFile(target) as source:
        members = {name: source.read(name) for name in source.namelist()}
    members["schema.json"] = json.dumps({"format": "immich-cn.dataset/2", "schemaVersion": 2}).encode()
    with zipfile.ZipFile(target, "w") as archive:
        for name, payload in members.items():
            archive.writestr(name, payload)
    errors: list[str] = []
    check_artifacts.check_dataset(dist, errors)
    assert any("规范格式版本" in error for error in errors), errors


def test_check_artifacts_rejects_dataset_without_notice(tmp_path: Path) -> None:
    dist = _make_dist(tmp_path)
    with zipfile.ZipFile(dist / "immich-cn-dataset-sqlite-v1.zip", "w") as archive:
        archive.writestr("immich-cn-dataset-v1.sqlite", b"SQLite format 3\x00")
        archive.writestr("schema.json", json.dumps({"format": "immich-cn.dataset/1", "schemaVersion": 1}))
        archive.writestr("README.txt", "canonical dataset\n")
    errors: list[str] = []
    check_artifacts.check_dataset(dist, errors)
    assert any("缺少成员" in error and "NOTICE.txt" in error for error in errors), errors
