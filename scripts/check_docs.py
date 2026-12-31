"""文档契约检查：阻止文档与实现再次漂移。

校验可机械判定的契约：
1. 文档中出现的 `IMMICH_*` 环境变量必须真的被实现，且实现的环境变量必须被记录；
2. 文档中的 `immich-cn <子命令> [--参数]` 必须存在于 CLI；
3. 文档中的 `make <目标>` 必须存在于 Makefile；
4. 挂载路径与 Immich 版本标签必须匹配；
5. Makefile、统一质量评分卡与 CI 的覆盖率门禁必须一致，且 CI 真正运行评分卡。
"""

from __future__ import annotations

import argparse
import re
import sys
import tomllib
from functools import cache
from pathlib import Path
from typing import Any

import yaml

#: 仅作为构建参数、上游 Immich 契约或外部镜像契约，不需要在本项目运行时代码中出现的变量。
BUILD_ONLY = {
    "IMMICH_BASE",
    "IMMICH_BASE_DIGEST",
    "IMMICH_ALLOW_EXTERNAL_PLUGINS",
    "IMMICH_ALLOW_SETUP",
    "IMMICH_CONFIG_FILE",
    "IMMICH_HELMET_FILE",
    "IMMICH_IGNORE_MOUNT_CHECK_ERRORS",
    "IMMICH_TRUSTED_PROXIES",
    "IMMICH_VERSION",
    "IMMICH_CN_DATA_DATE",
    "IMMICH_CN_HTTP_PORT",
    "IMMICH_MACHINE_LEARNING_ENABLED",
    "IMMICH_WORKERS_EXCLUDE",
    "IMMICH_WORKERS_INCLUDE",
}

#: 参与契约检查的文档（含贡献指南与安全策略，它们同样会引用路径与命令）
DOC_GLOBS = ("*.md", "docs/**/*.md", ".github/**/*.md")
#: 同样会被渲染成 Markdown 的附加文件：Release 说明、Issue 模板、示例注释。
RENDER_EXTRA_GLOBS = (
    ".github/*.md",
    ".github/ISSUE_TEMPLATE/*.yml",
    "examples/*.yml",
    "examples/nginx/*.conf",
)
#: 容器脚本中的注释会直接指导维护者判断 Immich 运行时行为，也纳入上游契约措辞检查。
CONTRACT_TEXT_GLOBS = ("docker/*.sh",)
CODE_GLOBS = (
    "src/**/*.py",
    "docker/*",
    "scripts/*",
    ".github/workflows/*.yml",
    ".github/*.md",
    "examples/*.yml",
    "examples/nginx/*.conf",
)

ENV_PATTERN = re.compile(r"\b(IMMICH_[A-Z0-9_]+)\b")
# 只允许行内空白，避免把「上一行以 immich-cn 结尾、下一行以别的单词开头」误判成子命令
CLI_PATTERN = re.compile(r"(?:^|[ \t`(])immich-cn[ \t]+([a-z-]+)((?:[ \t]+--[a-z-]+)*)", re.MULTILINE)
MAKE_PATTERN = re.compile(r"(?:^|[ \t`(])make[ \t]+([a-z][a-z-]{2,})", re.MULTILINE)
LANGS_PATH = "/i18n-iso-countries/langs"
FIRST_DOWNLOAD_MIB = 260
FORBIDDEN_POSITIONING = (
    "独立重写版本",
    "在保留相同数据格式与使用方式的前提下",
)
ABSOLUTE_CLAIMS = {
    "完全独立": "改用“独立实现”，并说明当前树与依赖事实",
    "完全无人值守": "改用“按设计无人值守”，并写明运行前提",
    "绝不会输出空": "改为按非空层级回退，并说明全空记录的校验边界",
    "不会发布坏数据": "改为已实现检查失败会阻断发布，不声称覆盖所有潜在缺陷",
    "零密钥": "改为“无需 API Key”，并说明默认 provider 的依赖",
}

#: 独立性声明只能写“当前树可核查事实”与“项目声明”。下面这些说法描述的是
#: 历史过程或法律状态，无法由当前提交验证，出现即视为文档缺陷。
PROCESS_OR_LEGAL_CLAIMS: dict[str, str] = {
    "也未从同类项目移植实现": "历史过程无法由当前树验证；改为限定扫描范围的核查结果",
    "未从同类项目移植": "历史过程无法由当前树验证；改为限定扫描范围的核查结果",
    "不是任何同类项目的重写版本": "历史过程且“任何”无法穷举；改为项目声明",
    "不是同类项目的重写版本": "历史过程无法由当前树验证；改为项目声明",
    "不包含、改写或复用": "过程断言；改为限定扫描范围的核查结果",
    "不包含任何同类项目": "“任何”无法穷举；改为限定扫描范围的核查结果",
    "不构成代码、数据或格式继承": "法律结论；改为描述消费者接口适配事实",
    "不构成任何格式继承": "法律结论；改为描述消费者接口适配事实",
    "不构成继承": "法律结论；改为描述消费者接口适配事实",
}

#: 文档只描述当前状态，不承载版本沿革、迁移过程或非现行名称。
CURRENT_STATE_FORBIDDEN = ("旧", "历史", "此前", "曾经")
ISO_DATE = re.compile(r"(?<!\d)20\d{2}-\d{2}-\d{2}(?!\d)")
DEVELOPMENT_RECORD_HEADING = re.compile(
    r"^#{1,6}\s+(?:ADR\b|架构决策|设计决策|关键设计决策|决策(?:背景|内容|原因|记录)|"
    r"开发(?:日志|过程|记录)|迭代记录|实施过程|变更历程|变异实验|(?:开发|项目)?复盘|"
    r"architecture decision record|development (?:log|diary))",
    re.IGNORECASE,
)

#: 独立性声明的锚点；README 与 licensing 都只保留项目声明，核查细节以 conventions 为唯一事实源。
INDEPENDENCE_ANCHOR = "本项目按独立实现组织"

#: 中国本地化是项目的主方向，README、专题文档、部署示例和时区默认值必须一致。
CHINA_LOCALIZATION_DOC = Path("docs/china.md")
CHINA_LOCALIZATION_ANCHOR = "immich-cn 为 Immich 提供中国本地化的反向地理编码地理数据"
CHINA_LOCALIZATION_AREAS = ("显示", "检索", "地图", "体验", "加速", "数据")
#: 文档只记录当前状态：专题文档不得再出现 roadmap / 进展类表述。
#: 不用「路线图」单字，因为正文需要说明"不能把路线图写成已完成事实"。
CHINA_LOCALIZATION_ROADMAP_TOKENS = ("演进路线", "进行中", "待办")
CHINA_TIMEZONE = "TZ: Asia/Shanghai"
MAKE_CHECK_DESCRIPTION = "lint + typecheck + test + docs + workflows + shellcheck"
CHINA_LOCALIZATION_OVERCLAIM = "完整行政区层级"
CHINA_ACCELERATION_DOC = Path("docs/china.md")
PROJECT_SCOPE_DOC = Path("docs/china.md")
PROJECT_SCOPE_ANCHOR = "规范定位"
PROJECT_SCOPE_SECTIONS = ("核心范围", "可选支持", "排除范围")
FORBIDDEN_SCOPE_PHRASES = ("本地化增强套件", "本地化不止于翻译", "六个层面", "六个支柱")
UPSTREAM_INTEGRATION_DOC = Path("docs/immich-integration.md")
UPSTREAM_INTEGRATION_TOKENS = (
    "集成类别",
    "map.repository.ts",
    "0 基",
    "PPLX",
    "PPLH",
    "reverseGeocodeMaxDistance",
    "字段约束",
    "cities500-immich-columns",
    "地点检索",
    "searchPlaces",
    "zh_Hans",
    "zh_Hant",
    "用户设置",
    "countryInfo.txt",
    "geodata-date.txt",
    "/_app/immutable",
    "exifInfo.timeZone",
    "IMMICH_CONFIG_FILE",
    "IMMICH_HELMET_FILE",
    "IMMICH_TRUSTED_PROXIES",
    "必须由上游修改",
)
CHINA_ACCELERATION_TOKENS = (
    "CDN",
    "jsDelivr",
    "cdn.jsdmirror.com",
    "IMMICH_CN_JSDELIVR_BASE",
    "jsdelivr_url.py",
    "不能代理 GitHub 发布资产",
    "发布资产",
    "Cache-Control",
    "/_app/immutable/",
    "/api/",
)
NGINX_EXAMPLE = Path("examples/nginx/immich-cn.conf")
NGINX_UPSTREAM_TOKENS = (
    "proxy_request_buffering off;",
    "client_body_buffer_size 1024k;",
    "client_max_body_size 50000M;",
    "proxy_read_timeout 600s;",
    "proxy_send_timeout 600s;",
    "send_timeout 600s;",
    "proxy_redirect off;",
)
COMPOSE_FULL_EXAMPLES = (
    Path("examples/compose.server.yml"),
    Path("examples/compose.acceleration.yml"),
)
COMPOSE_EXAMPLES = (*COMPOSE_FULL_EXAMPLES, Path("examples/compose.volume.yml"))
VALKEY_IMAGE = "docker.io/valkey/valkey:9@sha256:70739f85ad2ee01a726a965584a0f94895f01b0c60b3cc8b0aeef11eaa6888cf"
GHCR_MIRROR_DEFAULT = "ghcr.nju.edu.cn"
GHCR_MIRROR_ENV = "IMMICH_CN_GHCR_MIRROR"
CONTAINER_URL = "https://github.com/webees/immich-cn/pkgs/container/immich-cn"
TERMINOLOGY_DOC = Path("docs/conventions.md")
README_DIMENSION_LABELS = ("代码许可", "构建入口", "外部依赖", "行政区粒度", "发布方式")
README_DOC_LINK = re.compile(r"^\s*-\s+\[[^\]]+\]\((docs/[^)#]+\.md)\)", re.MULTILINE)
ENGLISH_ONLY_HEADING = re.compile(r"^#{2,6}\s+[A-Za-z][A-Za-z0-9 /&+-]*$")
TABLE_SEPARATOR = re.compile(r"^\|(?:\s*:?-{2,}:?\s*\|)+\s*$")
#: 本地 `make test` 与 CI 必须使用同一个覆盖率下限，否则「make check 全绿」不代表 CI 会绿。
COVERAGE_FLOOR = re.compile(r"--cov-fail-under=(\d+)")
SCORECARD_COVERAGE_FLOOR = re.compile(r"^COVERAGE_FLOOR\s*=\s*(\d+(?:\.\d+)?)\s*$", re.MULTILINE)
QUALITY_SCORECARD = Path("scripts/quality_scorecard.py")
QUALITY_SCORECARD_INVOCATION = "python scripts/quality_scorecard.py"
CI_QUALITY_SCORECARD_LINE = re.compile(r"^\s*python\s+scripts/quality_scorecard\.py(?:\s|$)")
PROSE_ENGLISH_TERMS = (
    "release",
    "image",
    "artifact",
    "manifest",
    "digest",
    "workflow",
    "pipeline",
    "validation",
    "coverage",
    "fingerprint",
    "snapshot",
    "provider",
    "fallback",
    "profile",
    "scope",
    "mirror",
    "origin",
    "rollback",
    "asset",
    "metadata",
    "contract",
    "dump",
    "canonical",
    "attestation",
    "keyless",
    "sidecar",
    "locale",
    "hierarchy",
    "runtime",
    "provenance",
    "smoke",
    "ingest",
    "search",
    "builder",
    "runner",
    "repository",
    "branch",
    "commit",
    "tag",
    "issue",
    "pull",
    "push",
    "merge",
    "review",
    "squash",
    "force",
    "actor",
    "pattern",
    "full",
    "base",
    "source",
    "dataset",
    "adapter",
)
PROSE_ENGLISH_PATTERN = re.compile(r"\b(" + "|".join(map(re.escape, PROSE_ENGLISH_TERMS)) + r")\b", re.IGNORECASE)
TECHNICAL_TERMS = (
    "artifact",
    "manifest",
    "checksum",
    "workflow",
    "pipeline",
    "cache",
    "coverage",
    "validation",
    "fingerprint",
    "release",
    "image",
    "digest",
    "provenance",
    "SBOM",
)

#: 时间承诺（“会在 N 天内回复”）无法保证，必须改为“通常”并注明不是承诺。
#: 已经带“通常”的句式视为合规，不再重复报警（否则护栏会自相矛盾）。
SLA_PROMISE = re.compile(r"(?<!通常)会\s*在\s*\d+\s*(?:个)?(?:天|日|小时|周|工作日)内")

#: Markdown 行内链接；只校验相对目标，外部 URL、锚点与 mailto 跳过。
MARKDOWN_LINK = re.compile(r"\[[^\]]*\]\(([^)]+)\)")
EXTERNAL_LINK_PREFIXES = ("http://", "https://", "#", "mailto:")
#: CJK 与全角标点；用于检测 Markdown 软换行在中文之间渲染出空格。
CJK_CHAR = re.compile(r"[\u3000-\u303f\u3400-\u4dbf\u4e00-\u9fff\uff00-\uffef]")
#: 行首即新块（标题/列表/表格/代码围栏/HTML），不与上一行合并。
MD_BLOCK_START = re.compile(r"^(#{1,6}\s|[-*+]\s|\d+[.)]\s|>|\||```|~~~|<|-{3,}$|={3,}$)")
#: 中文标点后紧跟空格：YAML 折叠标量把中文描述折行时会产生这种痕迹。
CJK_PUNCT_SPACE = re.compile(r"[、，。；：！？]\s")
ASSET_TOKEN = re.compile(r"\bimmich-cn-[A-Za-z0-9._<>-]+")
#: 文档里写死的镜像引用；只匹配具体 tag，占位符（如 `${VAR}`）不在此列。
IMAGE_REFERENCE = re.compile(r"ghcr\.io/webees/immich-cn(?:-server)?:([A-Za-z0-9._-]+)")
#: release.yml / _build-data.yml 真实推送的 tag 形态；语义版本不带 v 前缀。
IMAGE_TAG_PATTERN = re.compile(
    r"^(?:latest|release|release-\d{4}-\d{2}-\d{2}|\d{4}-\d{2}-\d{2}"
    r"|\d+\.\d+\.\d+(?:\.\d+)?(?:[-+][0-9A-Za-z.-]+)?|sha-[0-9a-f]{7,40})$"
)
PROJECT_VERSION_PATTERN = re.compile(r"^\d+\.\d+\.\d+\.\d+$")
CANONICAL_GEODATA = re.compile(r"^immich-cn-geodata-[a-z0-9-]+-(default|full)-v[0-9]+\.zip$")
INTERNAL_FILES = {"immich-cn-patterns-v1.tsv"}
LEGACY_ASSET_PREFIXES = ("geodata_admin_", "geodata_full", "geodata.zip")

#: 价值完全依赖"能被找到"的文件：必须在 README 或 docs 中被引用，否则等于隐藏文件。
#: 工作流也必须在文档里被点名，否则用户看不到「自动更新/清理/监控」到底由谁执行
DISCOVERABLE_GLOBS = ("NOTICE", "examples/*.yml", "examples/nginx/*.conf", "docs/*.md", ".github/workflows/*.yml")

#: 文档里以这些后缀出现的反引号路径必须是仓库中真实存在的文件
FILE_SUFFIXES = (".py", ".sh", ".toml", ".json", ".yml", ".yaml", ".md", ".cff", ".cfg", ".txt")
#: 这些前缀指向生成物、归档内部路径或外部仓库，不按仓库文件校验
RUNTIME_PATH_PREFIXES = (
    "build/",
    "dist/",
    ".cache/",
    "work/",
    "geodata/",
    "i18n-iso-countries/",
    "releases/",
    "package/",
    "/",
    "http",
    "ghcr.io",
)


def _read(paths: list[Path]) -> str:
    return "\n".join(path.read_text(encoding="utf-8") for path in paths)


def _expand(patterns: tuple[str, ...]) -> list[Path]:
    files: list[Path] = []
    for pattern in patterns:
        files.extend(sorted(Path().glob(pattern)))
    return [path for path in files if path.is_file()]


@cache
def _readme_text() -> str:
    return Path("README.md").read_text(encoding="utf-8")


@cache
def _pyproject_data() -> dict[str, Any]:
    return tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))


def _env_names(text: str) -> set[str]:
    return {name for name in ENV_PATTERN.findall(text) if not name.endswith("_")}


def _cli_surface() -> tuple[set[str], set[str]]:
    """从 CLI 解析器提取子命令与全部选项。"""
    from immich_cn.cli import build_parser

    parser = build_parser()
    commands: set[str] = set()
    flags: set[str] = set()
    # argparse 未提供公开的遍历接口，这里直接读取内部结构以获取完整契约
    for action in parser._actions:
        flags.update(action.option_strings)
        if isinstance(action, argparse._SubParsersAction):
            for name, sub in action.choices.items():
                commands.add(name)
                for sub_action in sub._actions:
                    flags.update(sub_action.option_strings)
    return commands, flags


#: argparse 自动提供的标准参数，不要求在文档中逐一列出。
STANDARD_CLI_FLAGS = frozenset({"-h", "--help", "--version"})


def _all_cli_flags() -> set[str]:
    """递归收集全部子命令（含嵌套，例如 ``artifact resolve``）的选项。"""
    from immich_cn.cli import build_parser

    flags: set[str] = set()

    def collect(parser: argparse.ArgumentParser) -> None:
        for action in parser._actions:
            flags.update(action.option_strings)
            if isinstance(action, argparse._SubParsersAction):
                for sub in action.choices.values():
                    collect(sub)

    collect(build_parser())
    return flags


def _make_targets() -> set[str]:
    targets: set[str] = set()
    for line in Path("Makefile").read_text(encoding="utf-8").splitlines():
        match = re.match(r"^([a-z][a-z-]*):", line)
        if match:
            targets.add(match.group(1))
    return targets


def check_env(doc_text: str, code_text: str, errors: list[str]) -> None:
    documented = _env_names(doc_text)
    implemented = _env_names(code_text)
    for name in sorted(documented - implemented):
        errors.append(f"文档记录了未实现的环境变量：{name}")
    for name in sorted(implemented - documented - BUILD_ONLY):
        errors.append(f"实现的环境变量未出现在文档中：{name}")


#: 需要在 README 配置总览中标注默认值的环境变量及其实现位置。
ENV_DEFAULT_FILES = {
    "IMMICH_CN_AMAP_QPS": Path("src/immich_cn/providers/amap.py"),
    "IMMICH_CN_AMAP_BATCH_SIZE": Path("src/immich_cn/providers/amap.py"),
    "IMMICH_CN_NOMINATIM_QPS": Path("src/immich_cn/providers/nominatim.py"),
    "IMMICH_CN_LOG_LEVEL": Path("src/immich_cn/logging_config.py"),
}
#: 默认值来自模块级 DEFAULT_COUNTRIES 常量的环境变量。
ENV_DEFAULT_COUNTRY_FILES = {
    "IMMICH_CN_AMAP_COUNTRIES": Path("src/immich_cn/providers/amap.py"),
    "IMMICH_CN_NOMINATIM_COUNTRIES": Path("src/immich_cn/providers/nominatim.py"),
}
#: 默认值按镜像角色不同的环境变量：服务端镜像直接指向 langs 目录，数据镜像指向其父目录。
SCOPE_SPECIFIC_ENV_DEFAULTS = {"IMMICH_CN_LANGS_DIR"}


def _implemented_env_defaults() -> dict[str, str]:
    """从实现源码解析文档表格需要标注的环境变量默认值。"""
    defaults: dict[str, str] = {}
    for name, path in ENV_DEFAULT_FILES.items():
        text = path.read_text(encoding="utf-8")
        match = re.search(rf'positive_int_env\(\s*"{name}"\s*,\s*(\d+)\s*\)', text)
        if match is None:
            match = re.search(rf'environ\.get\(\s*"{name}"\s*,\s*"([^"]*)"', text)
        if match is not None:
            defaults[name] = match.group(1)
    for name, path in ENV_DEFAULT_COUNTRY_FILES.items():
        codes = re.search(r"DEFAULT_COUNTRIES = \(([^)]*)\)", path.read_text(encoding="utf-8"))
        if codes is not None:
            defaults[name] = ",".join(re.findall(r'"([A-Za-z]{2})"', codes.group(1)))
    return defaults


def check_env_defaults(errors: list[str]) -> None:
    """README 配置总览记录的环境变量默认值必须与实现一致。"""
    path = Path("README.md")
    rows = re.findall(
        r"^\|\s*`(IMMICH_[A-Z0-9_]+)`\s*\|\s*`([^`]*)`\s*\|",
        path.read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    documented = dict(rows)
    implemented = _implemented_env_defaults()
    if not implemented:
        errors.append("未能从实现源码解析到环境变量默认值，护栏可能已失效")
        return
    for name, expected in sorted(implemented.items()):
        if name not in documented:
            errors.append(f"README.md 缺少 {name} 的默认值行（实现默认 {expected!r}）")
        elif documented[name] != expected:
            errors.append(f"README.md 记录 {name} 默认 {documented[name]!r}，实现为 {expected!r}")


def check_env_rows_consistent(errors: list[str]) -> None:
    """README 配置总览重复列出的同一环境变量，其默认值必须一致。

    同一变量在「服务端镜像」「数据镜像」两张表各写一份，重复维护同一事实；
    没有这道门禁时，改一处默认值就可能让两张表自相矛盾。

    ``SCOPE_SPECIFIC_ENV_DEFAULTS`` 内的变量默认值按镜像角色不同，属有意差异。
    """
    path = Path("README.md")
    seen: dict[str, str] = {}
    for name, default in re.findall(
        r"^\|\s*`(IMMICH_[A-Z0-9_]+)`\s*\|\s*`([^`]*)`\s*\|",
        path.read_text(encoding="utf-8"),
        re.MULTILINE,
    ):
        if name in SCOPE_SPECIFIC_ENV_DEFAULTS:
            continue
        if name in seen and seen[name] != default:
            errors.append(f"README.md 的 {name} 默认值前后不一致：{seen[name]!r} 与 {default!r}")
        seen.setdefault(name, default)


def check_cli(doc_text: str, errors: list[str]) -> None:
    commands, flags = _cli_surface()
    for command, flag_text in CLI_PATTERN.findall(doc_text):
        if command not in commands:
            errors.append(f"文档使用了不存在的子命令：immich-cn {command}")
        for flag in re.findall(r"--[a-z-]+", flag_text):
            if flag not in flags:
                errors.append(f"文档使用了不存在的参数：immich-cn {command} {flag}")


def check_cli_coverage(doc_text: str, errors: list[str]) -> None:
    """反向检查：实现里存在的每个 CLI 参数都必须在文档中出现。

    ``check_cli`` 只保证「文档写的参数存在」，不保证「存在的参数都被写到」。
    ``immich-cn verify --min-cn-ratio``（默认 0.90）曾因此在实现与源码注释里可调、
    却在 README/docs 中完全缺席，用户无从发现。
    """
    undocumented = sorted(
        flag
        for flag in _all_cli_flags() - STANDARD_CLI_FLAGS
        if not re.search(rf"(?<![A-Za-z0-9-]){re.escape(flag)}(?![A-Za-z0-9-])", doc_text)
    )
    if undocumented:
        errors.append("实现存在但文档未记录的 CLI 参数：" + "、".join(undocumented))


def check_make(doc_text: str, errors: list[str]) -> None:
    targets = _make_targets()
    for target in sorted(set(MAKE_PATTERN.findall(doc_text))):
        if target not in targets:
            errors.append(f"文档使用了不存在的 make 目标：make {target}")


def check_make_check_description(errors: list[str]) -> None:
    """文档必须完整描述 make check 的实际门禁集合。"""
    for path in (Path("CONTRIBUTING.md"), Path("docs/development.md")):
        if MAKE_CHECK_DESCRIPTION not in path.read_text(encoding="utf-8"):
            errors.append(f"{path} 的 make check 说明未覆盖实际门禁：{MAKE_CHECK_DESCRIPTION}")


def check_coverage_gate(errors: list[str]) -> None:
    """本地 ``make test`` 与统一评分卡必须使用同一个覆盖率下限，且 CI 必须运行评分卡。

    阈值只能有一个事实源，不能出现本地、评分卡和 CI 各自维护一份数字的漂移。
    """
    make_floor = COVERAGE_FLOOR.search(Path("Makefile").read_text(encoding="utf-8"))
    if make_floor is None:
        errors.append("Makefile 的 test 目标缺少 --cov-fail-under，make check 会弱于质量评分卡")
    if not QUALITY_SCORECARD.exists():
        errors.append(f"缺少统一质量评分卡：{QUALITY_SCORECARD}")
        return
    scorecard_text = QUALITY_SCORECARD.read_text(encoding="utf-8")
    scorecard_floors = SCORECARD_COVERAGE_FLOOR.findall(scorecard_text)
    if not scorecard_floors:
        errors.append(f"{QUALITY_SCORECARD} 缺少 COVERAGE_FLOOR 数值目标")
    elif len({float(value) for value in scorecard_floors}) != 1:
        errors.append(f"覆盖率门禁不一致：{QUALITY_SCORECARD} 定义了多个 COVERAGE_FLOOR")
    elif make_floor is not None and float(make_floor.group(1)) != float(scorecard_floors[0]):
        errors.append(f"覆盖率门禁不一致：质量评分卡 {scorecard_floors[0]}%，Makefile {make_floor.group(1)}%")

    try:
        workflow = yaml.safe_load(Path(".github/workflows/ci.yml").read_text(encoding="utf-8"))
    except yaml.YAMLError as error:
        errors.append(f"ci.yml 无法解析，不能确认质量评分卡已执行：{error}")
        return
    run_commands: list[str] = []
    jobs = workflow.get("jobs", {}) if isinstance(workflow, dict) else {}
    if isinstance(jobs, dict):
        for job in jobs.values():
            steps = job.get("steps", []) if isinstance(job, dict) else []
            if not isinstance(steps, list):
                continue
            for step in steps:
                command = step.get("run") if isinstance(step, dict) else None
                if isinstance(command, str):
                    run_commands.append(command)
    if not any(CI_QUALITY_SCORECARD_LINE.search(line) for command in run_commands for line in command.splitlines()):
        errors.append(f"ci.yml 未运行统一质量评分卡：{QUALITY_SCORECARD_INVOCATION}")


def check_langs_mounts(paths: list[Path], errors: list[str]) -> None:
    """挂载路径必须与其版本标注一致（这是曾经出过错的地方）。"""
    modern = "/usr/src/app/server/node_modules"
    legacy = "/usr/src/app/node_modules"
    for path in paths:
        lines = path.read_text(encoding="utf-8").splitlines()
        for index, line in enumerate(lines):
            if LANGS_PATH not in line:
                continue
            # 只取"最近的一条"版本标注，避免把上一条无关标注算进来（假拒绝）
            annotation = ""
            for previous in range(index - 1, max(-1, index - 4), -1):
                if "1.136" in lines[previous]:
                    annotation = lines[previous]
                    break
            if "< 1.136" in annotation and modern in line:
                errors.append(f"{path}:{index + 1} 标注为 < 1.136.0 却使用了 {modern} 路径")
            if ">= 1.136" in annotation and legacy in line and modern not in line:
                errors.append(f"{path}:{index + 1} 标注为 >= 1.136.0 却使用了 {legacy} 路径")

    # 数据镜像落地的 README 是用户唯一能看到的挂载说明：必须同时给出两个版本区间，
    # 只写 < 1.136 会让 1.136.0 ~ 3.2.x 的用户把覆盖包放错位置。
    install = Path("docker/install.sh")
    if install.exists():
        text = install.read_text(encoding="utf-8")
        if "node_modules/i18n-iso-countries" in text:
            for required, reason in (
                ("/usr/src/app/node_modules", "Immich < 1.136.0"),
                ("/usr/src/app/server/node_modules", "Immich 1.136.0 ~ 3.2.x"),
            ):
                if required not in text:
                    errors.append(f"{install} 生成的 README 未给出 {reason} 的 i18n 挂载路径（{required}）")


def check_discoverable(errors: list[str]) -> None:
    """关键文件必须至少被 README 或某个 docs 文档引用一次。"""
    readme = Path("README.md")
    roots = [readme, *sorted(Path("docs").glob("*.md"))]
    root_texts = {path: path.read_text(encoding="utf-8") for path in roots if path.exists()}

    def mentions(text: str, token: str) -> bool:
        pattern = rf"(?<![A-Za-z0-9_.-]){re.escape(token)}(?![A-Za-z0-9_.-])"
        return re.search(pattern, text) is not None

    for pattern in DISCOVERABLE_GLOBS:
        for path in sorted(Path().glob(pattern)):
            if not path.is_file():
                continue
            others = "\n".join(text for root, text in root_texts.items() if root != path)
            if not any(mentions(others, token) for token in (path.name, str(path))):
                errors.append(f"{path} 未被 README 或 docs 引用（用户无法发现）")


def check_numeric_contracts(errors: list[str]) -> None:
    """文档里的数字必须与实现一致（变体数、定时时刻、快照保留数量）。"""
    from immich_cn.packaging import build_variants
    from immich_cn.settings import DEFAULT_PATTERNS

    doc_text = _read(_expand(DOC_GLOBS))
    workflow = Path(".github/workflows/update-data.yml").read_text(encoding="utf-8")
    makefile = Path("Makefile").read_text(encoding="utf-8")

    if "镜像内置的是 full 数据集" in doc_text or "镜像内置的是完整数据集" in doc_text:
        errors.append("文档错误：镜像使用非 full 的 build/geodata，不能声称内置 full 数据集")
    if "默认在打包完成后删除" in doc_text:
        errors.append("文档错误：默认构建直接流式写 immich-cn-patterns-tsv-v1.gz，不生成明文 immich-cn-patterns-v1.tsv")

    expected_variants = len(build_variants(DEFAULT_PATTERNS))
    for match in re.finditer(r"(\d+)\s*个\s*(?:geodata\s*|地理数据)?(?:变体|variant)", doc_text):
        if int(match.group(1)) != expected_variants:
            errors.append(f"文档称 {match.group(1)} 个 geodata 变体，实际生成 {expected_variants} 个")

    cron = re.search(r'cron:\s*"(\d+)\s+(\d+)', workflow)
    if cron:
        minute, hour = int(cron.group(1)), int(cron.group(2))
        for match in re.finditer(r"UTC (\d{1,2}):(\d{2})", doc_text):
            if (int(match.group(1)), int(match.group(2))) != (hour, minute):
                errors.append(f"文档称 UTC {match.group(1)}:{match.group(2)}，实际 cron 为 {hour:02d}:{minute:02d}")
        beijing = (hour + 8) % 24
        for match in re.finditer(r"北京时间 (\d{1,2}):(\d{2})", doc_text):
            if (int(match.group(1)), int(match.group(2))) != (beijing, minute):
                errors.append(f"文档称北京时间 {match.group(1)}:{match.group(2)}，实际为 {beijing:02d}:{minute:02d}")

    retention = re.search(r"snapshot-retention:.*?default:\s*(\d+)", workflow, re.DOTALL)
    if retention:
        expected = int(retention.group(1))
        for match in re.finditer(r"保留最近\s*(\d+)\s*个\s*`data-\*`\s*快照", doc_text):
            if int(match.group(1)) != expected:
                errors.append(f"文档称保留最近 {match.group(1)} 个快照，实际默认 {expected}")

    make_download = re.search(r"build:.*?约\s*(\d+)\s*MiB", makefile)
    if not make_download:
        errors.append("Makefile 的 build 帮助未标注首次下载体积")
    elif int(make_download.group(1)) != FIRST_DOWNLOAD_MIB:
        errors.append(f"Makefile 称首次下载约 {make_download.group(1)} MiB，实际压缩下载约 {FIRST_DOWNLOAD_MIB} MiB")


def check_pattern_table(errors: list[str]) -> None:
    """README 的展示粒度表必须覆盖 `DEFAULT_PATTERNS` 的每一种 pattern。

    默认构建发布 7 种粒度；README 表若只列 5 种，`{admin_2} {admin_4}` 与
    `{admin_3} {admin_4}` 对应的 `immich-cn-geodata-admin2-admin4-*.zip` /
    `admin3-admin4-*.zip` 就没有文档入口，用户不读源码就不知道它们存在。
    """
    from immich_cn.settings import DEFAULT_PATTERNS

    readme = _readme_text()
    parts = readme.split("## 展示粒度", 1)
    if len(parts) != 2:
        errors.append("README 缺少「展示粒度」小节，无法校验 pattern 覆盖")
        return
    section = parts[1].split("\n## ", 1)[0]
    listed = set(re.findall(r"`(\{[^`]+\})`", section))
    missing = [pattern for pattern in DEFAULT_PATTERNS if pattern not in listed]
    if missing:
        errors.append(
            "README 的展示粒度表未覆盖默认发布的 pattern："
            + "、".join(f"`{pattern}`" for pattern in missing)
            + "（这些变体已经发布，缺文档入口会让用户找不到）"
        )


def check_source_contracts(errors: list[str]) -> None:
    """上游数据源清单必须与 docs/data-sources.md 的表格同步。

    新增或重命名 `SourceSpec` 时必须同步文档，否则文档会静默描述一套不存在的源。
    """
    from immich_cn.settings import geonames_sources, i18n_sources, natural_earth_source

    doc = Path("docs/data-sources.md").read_text(encoding="utf-8")
    country_placeholder = "{CC}.zip"
    for source in [*geonames_sources(), natural_earth_source(), *i18n_sources()]:
        if source.name.startswith("country_dump_"):
            marker = country_placeholder
        elif source.name == "i18nIsoCountries":
            marker = "i18n-iso-countries"
        else:
            marker = source.cache_filename
        if marker not in doc:
            errors.append(f"上游数据源 {source.name} 未在 docs/data-sources.md 记录（期望出现 {marker!r}）")


#: docs/conventions.md 的模块表行：| `module.py` | 职责 |
MODULE_TABLE_ROW = re.compile(
    r"^\|\s*`([a-z_][a-z0-9_]*\.py)`\s*\|\s*([^|]+?)\s*\|",
    re.MULTILINE,
)


def check_module_name_table(errors: list[str]) -> None:
    """命名规范表里的模块名必须存在。"""
    path = Path("docs/conventions.md")
    rows = MODULE_TABLE_ROW.findall(path.read_text(encoding="utf-8"))
    if not rows:
        errors.append(f"{path} 的模块表未解析到任何模块，护栏可能已失效")
        return
    existing = {module.name for module in Path("src/immich_cn").rglob("*.py")}
    for module, _ in rows:
        if module not in existing:
            errors.append(f"{path} 标记的模块名 {module} 在 src/immich_cn 中不存在")


def check_referenced_paths(doc_files: list[Path], errors: list[str]) -> None:
    """文档中引用的仓库文件必须真实存在（防止重构后路径静默失效）。"""
    inline = re.compile(r"`([^`\s]+)`")
    for path in doc_files:
        for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            for token in inline.findall(line):
                raw = token.rstrip("。，,.)")
                if any(char in raw for char in "*<>${}|"):
                    continue
                candidate = raw
                if ":" in raw:  # `path.py:symbol` 形式
                    head, _, tail = raw.partition(":")
                    if head.endswith(FILE_SUFFIXES) and tail:
                        candidate = head
                if not candidate.endswith(FILE_SUFFIXES):
                    continue
                # 只校验"含目录的相对路径"；裸文件名多指归档内部或生成物，不在此校验
                if "/" not in candidate:
                    continue
                if candidate.startswith(RUNTIME_PATH_PREFIXES):
                    continue
                if not Path(candidate).exists():
                    errors.append(f"{path}:{line_number} 引用了不存在的文件：`{candidate}`")


def check_project_positioning(errors: list[str]) -> None:
    """项目定位必须保持独立实现，且上游启发只在 README 底部致谢中出现。"""
    readme = _readme_text()
    for phrase in FORBIDDEN_POSITIONING:
        if phrase in readme:
            errors.append(f"README 出现错误的项目定位：{phrase}")

    marker = "## 致谢说明"
    upstream = "https://github.com/ZingLix/immich-geodata-cn"
    positions = [index for index, line in enumerate(readme.splitlines(), start=1) if upstream in line]
    if len(positions) != 1:
        errors.append("README 对 ZingLix/immich-geodata-cn 的引用必须且只能出现在底部致谢中")
        return
    marker_line = next(
        (index for index, line in enumerate(readme.splitlines(), start=1) if line.strip() == marker),
        None,
    )
    if marker_line is None or positions[0] < marker_line:
        errors.append("对 ZingLix/immich-geodata-cn 的引用必须位于 README 底部致谢")


def check_china_localization_contract(errors: list[str]) -> None:
    """项目定位必须引用唯一 scope 文档，并区分 core 与 optional support。"""
    readme = _readme_text()
    if CHINA_LOCALIZATION_ANCHOR not in readme:
        errors.append(f"README 缺少中国本地化定位锚点：{CHINA_LOCALIZATION_ANCHOR}")
    if "docs/china.md" not in readme:
        errors.append("README 必须链接 docs/china.md，统一范围、本地化边界与加速边界")
    if CHINA_LOCALIZATION_OVERCLAIM in readme:
        errors.append(f"README 不应把当前未完成的目标写成既成事实：{CHINA_LOCALIZATION_OVERCLAIM}")
    for phrase in FORBIDDEN_SCOPE_PHRASES:
        if phrase in readme:
            errors.append(f"README 使用了已废弃的范围表述：{phrase}")

    if not CHINA_LOCALIZATION_DOC.exists():
        errors.append(f"缺失中国本地化专题文档：{CHINA_LOCALIZATION_DOC}")
        return
    doc = CHINA_LOCALIZATION_DOC.read_text(encoding="utf-8")
    for area in CHINA_LOCALIZATION_AREAS:
        if f"| {area} |" not in doc:
            errors.append(f"{CHINA_LOCALIZATION_DOC} 的 core/optional scope 表缺少「{area}」行")
    for token in CHINA_LOCALIZATION_ROADMAP_TOKENS:
        if token in doc:
            errors.append(f"{CHINA_LOCALIZATION_DOC} 不应记录 roadmap / 进展类内容：{token}")

    if not PROJECT_SCOPE_DOC.exists():
        errors.append(f"缺失项目 scope 文档：{PROJECT_SCOPE_DOC}")
    else:
        scope = PROJECT_SCOPE_DOC.read_text(encoding="utf-8")
        if PROJECT_SCOPE_ANCHOR not in scope:
            errors.append(f"{PROJECT_SCOPE_DOC} 缺少 canonical positioning：{PROJECT_SCOPE_ANCHOR}")
        for section in PROJECT_SCOPE_SECTIONS:
            if section not in scope:
                errors.append(f"{PROJECT_SCOPE_DOC} 缺少 scope section：{section}")
        for phrase in FORBIDDEN_SCOPE_PHRASES:
            if phrase in scope:
                errors.append(f"{PROJECT_SCOPE_DOC} 使用了已废弃的范围表述：{phrase}")

    if not CHINA_ACCELERATION_DOC.exists():
        errors.append(f"缺失中国加速专题文档：{CHINA_ACCELERATION_DOC}")
    else:
        acceleration = CHINA_ACCELERATION_DOC.read_text(encoding="utf-8")
        missing = [token for token in CHINA_ACCELERATION_TOKENS if token not in acceleration]
        if missing:
            errors.append(f"{CHINA_ACCELERATION_DOC} 缺少加速边界：{'、'.join(missing)}")
        for example in ("../examples/compose.acceleration.yml", "../examples/nginx/immich-cn.conf"):
            if example not in acceleration:
                errors.append(f"{CHINA_ACCELERATION_DOC} 未引用可执行示例：{example}")

    if CHINA_TIMEZONE not in Path("docs/deployment.md").read_text(encoding="utf-8"):
        errors.append(f"docs/deployment.md 缺少中国本地化默认时区：{CHINA_TIMEZONE}")
    for path in sorted(Path("examples").glob("*.yml")):
        try:
            parsed = yaml.safe_load(path.read_text(encoding="utf-8"))
        except yaml.YAMLError as error:
            errors.append(f"{path} YAML 解析失败，无法校验中国本地化默认时区：{error}")
            continue
        services = parsed.get("services", {}) if isinstance(parsed, dict) else {}
        for service_name in ("immich-server", "immich-machine-learning"):
            service = services.get(service_name) if isinstance(services, dict) else None
            if not isinstance(service, dict):
                continue
            environment = service.get("environment")
            if not isinstance(environment, dict) or environment.get("TZ") != "Asia/Shanghai":
                errors.append(f"{path}:{service_name} 缺少中国本地化默认时区：{CHINA_TIMEZONE}")


def check_documentation_language(errors: list[str]) -> None:
    """文档以中文为主，只有专有名词与标识符保留英文，并保留术语入口。"""
    readme = _readme_text()
    if "[![Data Update]" not in readme:
        errors.append("README 的 data update badge alt text 必须使用英文简写 [![Data Update]")
    if "[![全自动更新数据]" in readme:
        errors.append("README 的 data update badge 仍使用过长的中文 alt text")
    if "docs/conventions.md" not in readme:
        errors.append("README 必须链接 docs/conventions.md，明确术语与命名约定")
    if not TERMINOLOGY_DOC.exists():
        errors.append(f"缺失技术术语规范：{TERMINOLOGY_DOC}")
        return
    terminology = TERMINOLOGY_DOC.read_text(encoding="utf-8")
    missing = [term for term in TECHNICAL_TERMS if f"| `{term}` |" not in terminology]
    if missing:
        errors.append(f"{TERMINOLOGY_DOC} 术语表缺少英文核心术语：{'、'.join(missing)}")


def check_registry_mirror_contract(errors: list[str]) -> None:
    """中国 deploy 示例必须默认使用可达 GHCR mirror，并保留用户覆盖入口。"""
    required_docs = (Path("README.md"), Path("docs/deployment.md"), Path("docs/packages.md"))
    for path in (*required_docs, *sorted(Path("examples").glob("compose.*.yml"))):
        if not path.exists():
            errors.append(f"缺少 GHCR mirror 契约文件：{path}")
            continue
        text = path.read_text(encoding="utf-8")
        if GHCR_MIRROR_DEFAULT not in text:
            errors.append(f"{path} 未默认使用中国 GHCR mirror：{GHCR_MIRROR_DEFAULT}")
        if GHCR_MIRROR_ENV not in text:
            errors.append(f"{path} 未提供 GHCR mirror 覆盖入口：{GHCR_MIRROR_ENV}")

    pyproject = _pyproject_data()
    container_url = ((pyproject.get("project") or {}).get("urls") or {}).get("Container Image")
    if container_url != CONTAINER_URL:
        errors.append(f"pyproject.toml 的 Container Image 必须是 {CONTAINER_URL}，当前为 {container_url!r}")


def check_security_policy_contract(errors: list[str]) -> None:
    """安全策略必须说明脚本实际使用的 GitHub API 传输方式。"""
    policy = Path("SECURITY.md").read_text(encoding="utf-8")
    scripts = "\n".join(path.read_text(encoding="utf-8") for path in sorted(Path("scripts").glob("*.py")))
    if "urllib.request" in scripts and "urllib" not in policy:
        errors.append("SECURITY.md 未说明 Python 脚本使用 urllib 访问 GitHub API")


def check_image_tag_examples(doc_files: list[Path], errors: list[str]) -> None:
    """文档里写死的 GHCR tag 必须符合真实发布形态。

    镜像 tag 是 `3.3.0.1`（没有 `v` 前缀），Git Release tag 才是 `v3.3.0.1`。
    文档若把两者混写，用户复制命令会直接 `not found`，而这类错误没有机械护栏能发现。
    """
    checked = 0
    doc_text = "\n".join(path.read_text(encoding="utf-8") for path in doc_files)
    for path in doc_files:
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            for tag in IMAGE_REFERENCE.findall(line):
                checked += 1
                if not IMAGE_TAG_PATTERN.match(tag):
                    errors.append(
                        f"{path}:{number} 的镜像 tag {tag!r} 不符合发布契约"
                        "（Immich 对齐版本不带 v 前缀，可用形态见 docs/packages.md）"
                    )
    if checked == 0:
        errors.append("文档中没有任何具体的 GHCR 镜像 tag 示例，镜像 tag 护栏可能已失效")
    init_match = re.search(
        r'__version__\s*=\s*"([^"]+)"',
        Path("src/immich_cn/__init__.py").read_text(encoding="utf-8"),
    )
    if init_match and f"ghcr.io/webees/immich-cn:{init_match.group(1)}" not in doc_text:
        errors.append(f"文档缺少当前项目版本 {init_match.group(1)} 的 GHCR 镜像示例")
    packages = Path("docs/packages.md")
    if packages.exists() and "OCI 引用对象" not in packages.read_text(encoding="utf-8"):
        errors.append(f"{packages} 未说明软件包页面上的 sha256-<digest> 引用标签不是发布镜像")


def check_immich_integration_contract(errors: list[str]) -> None:
    """Immich 上游依赖、配置边界与不可修改项必须有唯一契约文档。"""
    readme = _readme_text()
    if "docs/immich-integration.md" not in readme:
        errors.append("README 必须链接 docs/immich-integration.md")
    if not UPSTREAM_INTEGRATION_DOC.exists():
        errors.append(f"缺失 Immich integration contract：{UPSTREAM_INTEGRATION_DOC}")
        return
    text = UPSTREAM_INTEGRATION_DOC.read_text(encoding="utf-8")
    missing = [token for token in UPSTREAM_INTEGRATION_TOKENS if token not in text]
    if missing:
        errors.append(f"{UPSTREAM_INTEGRATION_DOC} 缺少上游 integration 契约：{'、'.join(missing)}")


def check_immich_column_contract(errors: list[str]) -> None:
    """Immich TSV 字段说明必须明确 0 基下标，避免“第一列”歧义。"""
    integration = UPSTREAM_INTEGRATION_DOC.read_text(encoding="utf-8")
    if "第 1 列" in integration and "0 基下标" not in integration:
        errors.append(f"{UPSTREAM_INTEGRATION_DOC} 的列术语缺少 0 基下标定义")
    architecture = Path("docs/architecture.md").read_text(encoding="utf-8")
    if "第 1 列（0 基）是展示名" not in architecture:
        errors.append("docs/architecture.md 未明确 cities500.txt 的第 1 列（0 基）是展示名")
    if "第 0 列（0 基）是键，第 1 列（0 基）是名称" not in architecture:
        errors.append("docs/architecture.md 未明确 admin1/admin2 的键与名称位于第 0、1 列（0 基）")
    if "第 1 列（0 基）作为展示名" not in integration:
        errors.append(f"{UPSTREAM_INTEGRATION_DOC} 未明确 cities500.txt 的第 1 列（0 基）作为展示名")


def check_immich_ui_locale_contract(errors: list[str]) -> None:
    """Immich 已内置中文 locale，不应再把它列为需要上游修改。"""
    integration = UPSTREAM_INTEGRATION_DOC.read_text(encoding="utf-8")
    for line in integration.splitlines():
        if line.startswith("| 必须由上游修改 |") and "界面翻译" in line:
            errors.append(f"{UPSTREAM_INTEGRATION_DOC} 不应把 Immich 已内置的界面翻译列为「必须由上游修改」")
    localization = CHINA_LOCALIZATION_DOC.read_text(encoding="utf-8")
    if "zh_Hans" not in localization or "zh_Hant" not in localization:
        errors.append(f"{CHINA_LOCALIZATION_DOC} 未记录 Immich 内置的中文 UI locale")
    if "v3.2.4" not in integration or "v3.3.0" not in integration:
        errors.append(f"{UPSTREAM_INTEGRATION_DOC} 未覆盖 v3.2.4 与 v3.3.0 的 UI locale 边界")


def check_nginx_upstream_contract(errors: list[str]) -> None:
    """Nginx 示例必须覆盖 Immich 上传、WebSocket 和静态错误响应边界。"""
    if not NGINX_EXAMPLE.exists():
        errors.append(f"缺失 Nginx 示例：{NGINX_EXAMPLE}")
        return
    text = NGINX_EXAMPLE.read_text(encoding="utf-8")
    missing = [token for token in NGINX_UPSTREAM_TOKENS if token not in text]
    if missing:
        errors.append(f"{NGINX_EXAMPLE} 缺少 Immich reverse proxy 配置：{'、'.join(missing)}")
    if re.search(r"add_header\s+Cache-Control[^\n;]*\balways\b", text):
        errors.append(f"{NGINX_EXAMPLE} 的 Cache-Control 使用 always，会把 404/500 等错误响应也标成长期缓存")


def check_immich_compose_contract(errors: list[str]) -> None:
    """Compose 示例必须跟随 Immich 3.3 的媒体路径与核心服务拓扑。"""
    for path in COMPOSE_EXAMPLES:
        if not path.exists():
            errors.append(f"缺失 Compose 示例：{path}")
            continue
        text = path.read_text(encoding="utf-8")
        if "${UPLOAD_LOCATION}:/data" not in text:
            errors.append(f"{path} 未把 Immich v3.3 媒体目录挂载到 /data")
        if "/usr/src/app/upload" in text:
            errors.append(f"{path} 仍使用旧媒体路径 /usr/src/app/upload")
    for path in COMPOSE_FULL_EXAMPLES:
        text = path.read_text(encoding="utf-8")
        if "\n  immich-machine-learning:\n" not in text or "model-cache:/cache" not in text:
            errors.append(f"{path} 缺少 immich-machine-learning 或 model-cache 持久化")
        if VALKEY_IMAGE not in text:
            errors.append(f"{path} 未使用 Immich v3.3 compose 对齐的 Valkey 9 digest")


def check_timezone_api_contract(errors: list[str]) -> None:
    """timezone 工具的文档必须描述 PATCH 优先、PUT fallback 的实际实现。"""
    timezone_doc = Path("docs/timezone.md")
    text = timezone_doc.read_text(encoding="utf-8")
    if "PATCH /api/assets" not in text:
        errors.append(f"{timezone_doc} 未说明 timezone 工具优先使用 PATCH /api/assets")
    if "并通过 `PUT /api/assets` 批量更新" in text:
        errors.append(f"{timezone_doc} 仍把 PUT 写成无条件批量更新方法，遗漏 404/405 fallback 边界")
    integration = UPSTREAM_INTEGRATION_DOC.read_text(encoding="utf-8")
    if "PATCH /api/assets" not in integration or "PUT" not in integration:
        errors.append(f"{UPSTREAM_INTEGRATION_DOC} 未完整记录 timezone API 的 PATCH/fallback 契约")


def check_absolute_claims(paths: list[Path], errors: list[str]) -> None:
    """拒绝没有范围、条件与例外的绝对化承诺。"""
    for path in paths:
        if path.name == "conventions.md":
            continue
        text = path.read_text(encoding="utf-8")
        for phrase, replacement in ABSOLUTE_CLAIMS.items():
            if phrase in text:
                errors.append(f"{path} 使用绝对化表述 {phrase!r}；{replacement}")


def check_process_or_legal_claims(paths: list[Path], errors: list[str]) -> None:
    """拒绝无法从当前树验证的历史过程断言与法律结论。"""
    for path in paths:
        if path.name == "conventions.md":
            continue
        text = path.read_text(encoding="utf-8")
        for phrase, replacement in PROCESS_OR_LEGAL_CLAIMS.items():
            if phrase in text:
                errors.append(f"{path} 出现不可验证或越界声明 {phrase!r}；{replacement}")


def check_current_state_docs(paths: list[Path], errors: list[str]) -> None:
    """文档不得记录非当前版本、非现行名称或版本沿革。"""
    for path in paths:
        text = path.read_text(encoding="utf-8")
        for phrase in CURRENT_STATE_FORBIDDEN:
            if phrase in text:
                errors.append(f"{path} 记录了非当前状态内容：{phrase!r}")
        if path.suffix == ".md":
            if "adr" in (part.casefold() for part in path.parts[:-1]):
                errors.append(f"{path} 是开发过程记录目录中的文档")
            for number, line in enumerate(text.splitlines(), start=1):
                if DEVELOPMENT_RECORD_HEADING.match(line.strip()):
                    errors.append(f"{path}:{number} 含开发过程记录标题")
                match = ISO_DATE.search(line)
                if match:
                    errors.append(
                        f"{path}:{number} 记录了日期化历史证据 {match.group(0)!r}；"
                        "改为当前契约，并把时效性实测留在议题、PR 或发布证据中"
                    )


def check_independence_guidance(errors: list[str]) -> None:
    """独立性声明必须标注为项目声明，并指向核查范围与边界。

    声明正文只在 conventions 里写一次；README 与 licensing 保留锚点句并链接过去，
    避免同一段独立性描述在三处重复维护。
    """
    for path, conventions_link in (
        (Path("README.md"), "docs/conventions.md"),
        (Path("docs/licensing.md"), "conventions.md"),
    ):
        paragraphs = [line for line in path.read_text(encoding="utf-8").splitlines() if INDEPENDENCE_ANCHOR in line]
        paragraph = paragraphs[0] if paragraphs else ""
        if not paragraph:
            errors.append(f"{path} 独立性声明缺少锚点短语：{INDEPENDENCE_ANCHOR}")
        elif len(paragraphs) > 1:
            errors.append(f"{path} 独立性声明出现 {len(paragraphs)} 处，正文只应在 conventions 写一次")
        elif conventions_link not in paragraph:
            errors.append(f"{path} 独立性声明必须链接 {conventions_link} 的核查范围与边界")


def check_sla_promises(paths: list[Path], errors: list[str]) -> None:
    """拒绝无法保证的响应时间承诺。"""
    for path in paths:
        if path.name == "conventions.md":
            continue
        for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            match = SLA_PROMISE.search(line)
            if match:
                errors.append(f"{path}:{line_number} 出现时间承诺 {match.group(0)!r}；改为“通常……，不是服务水平承诺”")


def check_markdown_links(doc_files: list[Path], errors: list[str]) -> None:
    """Markdown 相对链接必须指向仓库中真实存在的文件或目录。"""
    checked = 0
    for path in doc_files:
        for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            for raw in MARKDOWN_LINK.findall(line):
                target = raw.split("#")[0].strip()
                if not target or target.startswith(EXTERNAL_LINK_PREFIXES):
                    continue
                checked += 1
                if not (path.parent / target).resolve().exists():
                    errors.append(f"{path}:{line_number} 的 Markdown 链接目标不存在：{raw}")
    if checked == 0:
        errors.append("Markdown 链接检查未解析到任何相对链接，护栏可能已失效")


def check_readme_dimensions(errors: list[str]) -> None:
    """README 只保留五个短维度，避免首页再次堆成功能清单。"""
    path = Path("README.md")
    lines = path.read_text(encoding="utf-8").splitlines()
    header = next((index for index, line in enumerate(lines) if line.strip() == "| 维度 | 设计 |"), None)
    if header is None:
        errors.append(f"{path} 缺少「| 维度 | 设计 |」表头，维度护栏可能已失效")
        return
    if header + 1 >= len(lines) or not TABLE_SEPARATOR.match(lines[header + 1].strip()):
        errors.append(f"{path}:{header + 2} 维度表缺少分隔行")
        return

    labels: list[str] = []
    for line in lines[header + 2 :]:
        if not line.startswith("|"):
            break
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if cells:
            labels.append(cells[0])
    if tuple(labels) != README_DIMENSION_LABELS:
        errors.append(
            f"{path} 维度表必须且只能按顺序包含：{'、'.join(README_DIMENSION_LABELS)}；"
            f"当前为：{'、'.join(labels) or '空'}"
        )


def check_readme_doc_index(errors: list[str]) -> None:
    """README 文档索引必须覆盖全部 docs/*.md，且每个入口只出现一次。"""
    path = Path("README.md")
    text = path.read_text(encoding="utf-8")
    parts = text.split("## 文档索引", 1)
    if len(parts) != 2:
        errors.append(f"{path} 缺少「文档索引」小节")
        return
    section = parts[1].split("\n## ", 1)[0]
    links = README_DOC_LINK.findall(section)
    duplicates = sorted({link for link in links if links.count(link) > 1})
    expected = {path.as_posix() for path in sorted(Path("docs").glob("*.md"))}
    missing = sorted(expected - set(links))
    if duplicates:
        errors.append(f"{path} 的文档索引存在重复入口：{'、'.join(duplicates)}")
    if missing:
        errors.append(f"{path} 的文档索引缺少：{'、'.join(missing)}")


def check_markdown_layout(paths: list[Path], errors: list[str]) -> None:
    """标题与表格排版必须整齐：二级以下标题不能用纯英文，表格不能断行。"""
    for path in paths:
        lines = path.read_text(encoding="utf-8").splitlines()
        in_fence = False
        index = 0
        while index < len(lines):
            raw = lines[index]
            stripped = raw.strip()
            if stripped.startswith(("```", "~~~")):
                in_fence = not in_fence
                index += 1
                continue
            if in_fence:
                index += 1
                continue
            if ENGLISH_ONLY_HEADING.match(stripped):
                errors.append(f"{path}:{index + 1} 二级以下标题不能使用纯英文：{stripped}")
            if raw.startswith("|"):
                start = index
                block: list[tuple[int, str]] = []
                while index < len(lines) and lines[index].startswith("|"):
                    block.append((index + 1, lines[index]))
                    index += 1
                if len(block) < 2 or not TABLE_SEPARATOR.match(block[1][1].strip()):
                    errors.append(f"{path}:{start + 1} 表格缺少表头或分隔行，可能已被正文打断")
                    continue
                widths = [len(line.strip().strip("|").split("|")) for _, line in block]
                if len(set(widths)) != 1:
                    errors.append(f"{path}:{start + 1} 表格各行列数不一致：{widths}")
                continue
            index += 1


def check_prose_language(paths: list[Path], errors: list[str]) -> None:
    """散文中的通用英文词必须有中文写法，代码标识符与专有名词除外。"""
    for path in paths:
        lines = path.read_text(encoding="utf-8").splitlines()
        in_fence = False
        for number, line in enumerate(lines, start=1):
            stripped = line.strip()
            if stripped.startswith(("```", "~~~")):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            prose = re.sub(r"`[^`]*`", " ", line)
            prose = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", prose)
            prose = re.sub(r"https?://\S+", " ", prose)
            match = PROSE_ENGLISH_PATTERN.search(prose)
            if match:
                errors.append(f"{path}:{number} 散文使用了应中文化的英文词 {match.group(1)!r}：{stripped[:120]}")


def _manifest_top_level_keys() -> set[str]:
    """从实现提取 manifest 顶层字段：as_manifest 的返回字面量与 packaging 的赋值。"""
    import ast

    keys: set[str] = set()
    tree = ast.parse(Path("src/immich_cn/pipeline.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "as_manifest":
            for sub in ast.walk(node):
                if isinstance(sub, ast.Return) and isinstance(sub.value, ast.Dict):
                    keys.update(key.value for key in sub.value.keys if isinstance(key, ast.Constant))
    packaging = Path("src/immich_cn/packaging.py").read_text(encoding="utf-8")
    keys.update(re.findall(r'manifest\["([A-Za-z0-9_]+)"\]\s*=', packaging))
    return keys


def check_manifest_field_docs(errors: list[str]) -> None:
    """docs/data-format.md 必须记录清单的每个顶层字段。"""
    doc = Path("docs/data-format.md").read_text(encoding="utf-8")
    keys = _manifest_top_level_keys()
    if not keys:
        errors.append("未能从实现提取 manifest 顶层字段，护栏可能已失效")
        return
    for key in sorted(keys):
        if key not in doc:
            errors.append(f"docs/data-format.md 未记录清单顶层字段：{key}")


def check_manifest_stats_scope(errors: list[str]) -> None:
    """manifest 的 stats 是规范层 full 口径，文档必须写明，否则会被当成某个 zip 的行数。"""
    path = Path("docs/data-format.md")
    doc = path.read_text(encoding="utf-8")
    if "stats" not in doc:
        return  # 顶层字段护栏已保证 stats 出现，这里只在该前提成立时补充口径要求
    required = (
        "sourcePlaces",
        "extraPlaces",
        "outputPlaces",
        "droppedCities",
        "droppedExtra",
        "cities500.txt",
    )
    missing = [token for token in required if token not in doc]
    if missing:
        errors.append(
            f"{path} 未说明 stats 口径，缺少：{'、'.join(missing)}（stats 是规范层 full 口径，不等于某个 zip 的行数）"
        )
    if not re.search(r"`adminEntries`[^。\n]*不等于[^。\n]*`admin_areas`", doc):
        errors.append(f"{path} 未说明 adminEntries 是全局行政代码表条目数，不等于 admin_areas 表行数")


def check_cjk_soft_breaks(doc_files: list[Path], errors: list[str]) -> None:
    """中文段落内的软换行会被 Markdown 渲染成空格，必须合并为单行。"""
    checked = 0
    for path in doc_files:
        lines = path.read_text(encoding="utf-8").splitlines()
        in_fence = False
        for index in range(len(lines) - 1):
            raw = lines[index]
            if raw.strip().startswith(("```", "~~~")):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            current = raw.rstrip()
            following = lines[index + 1].strip()
            if not current or not following:
                continue
            if current.strip().startswith(">") and following.startswith(">"):
                left = re.sub(r"^\s*>+\s?", "", current.strip())
                right = re.sub(r"^\s*>+\s?", "", following)
                checked += 1
                if left and right and CJK_CHAR.search(left[-1]) and CJK_CHAR.search(right[0]):
                    errors.append(f"{path}:{index + 2} 引用块内的中文软换行会在渲染时插入空格，请合并为一行")
                continue
            if MD_BLOCK_START.match(following):
                continue
            checked += 1
            if CJK_CHAR.search(current[-1]) and CJK_CHAR.search(following[0]):
                errors.append(f"{path}:{index + 2} 中文软换行会在渲染时插入空格，请与本段合并为一行")
    if checked == 0:
        errors.append("CJK 软换行检查未扫描到任何续行，护栏可能已失效")


def check_citation_spacing(errors: list[str]) -> None:
    """CITATION.cff 的字符串不应在中文标点后出现空格（YAML 折叠标量会引入）。"""
    try:
        import yaml
    except ModuleNotFoundError:  # pragma: no cover - 依赖已在 dev extra 中声明
        errors.append("缺少 PyYAML，无法校验 CITATION.cff")
        return

    path = Path("CITATION.cff")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as error:
        errors.append(f"{path} 不是合法 YAML：{error}")
        return

    def strings(value: object):
        if isinstance(value, str):
            yield value
        elif isinstance(value, dict):
            for item in value.values():
                yield from strings(item)
        elif isinstance(value, list):
            for item in value:
                yield from strings(item)

    for text in strings(data):
        match = CJK_PUNCT_SPACE.search(text)
        if match:
            errors.append(
                f"{path} 的字符串在中文标点后出现空格（{match.group(0)!r}）：{text[:40]!r}"
                "；YAML 折叠标量折行会引入空格，请写成单行"
            )
            break


#: Immich 改读 countryInfo.txt 的分界点，经上游源码核对：v3.0.0 ~ v3.2.4 仍在
#: `map.repository.ts` 里 `import { getName } from 'i18n-iso-countries'`，v3.3.0 才移除并改读 countryInfo。
COUNTRYINFO_BOUNDARY = "3.3.0 起改读 countryInfo.txt"
#: 前置负向断言避免把正确的「3.3.0 起改读」误判为过时的「3.0 起改读」。
COUNTRYINFO_STALE = re.compile(r"(?<![0-9.])(3\.0 起改读|1\.136\.0 ~ 2\.x)")


#: ADM4 覆盖的常见误读写法：把「要素数量」说成「代码数量」，或断言 GeoNames 几乎没有乡镇要素。
ADM4_MISLEADING = (
    "几乎没有乡镇级",
    "ADM4（乡镇）在 GeoNames 中仅 73 条",
    "带 `admin4` 代码的只有 73 条",
    "带 admin4 代码的只有 73 条",
)


def check_adm4_coverage_wording(paths: list[Path], errors: list[str]) -> None:
    """ADM4 的表述必须区分「要素数量」与「带 admin4 代码的数量」。

    GeoNames 是滚动数据，要素数量和代码覆盖都会变化；文档应说明四级回退取决于当前
    行政代码与匹配策略，而不是写死某一批数据的计数。
    """
    claims = 0
    for path in paths:
        text = path.read_text(encoding="utf-8")
        for phrase in ADM4_MISLEADING:
            if phrase in text:
                errors.append(f"{path} 使用会被误读的 ADM4 表述（{phrase}）；应区分要素数与带 admin4 代码的数量")
        if "ADM4" in text and "admin4" in text and ("回退" in text or "覆盖" in text):
            claims += 1
    if claims == 0:
        errors.append("没有文档说明 ADM4 的代码覆盖与回退边界，护栏可能已失效")


def check_immich_countryinfo_boundary(paths: list[Path], errors: list[str]) -> None:
    """Immich 国家名来源的版本分界必须写对（上游核对为 3.3.0，而非 3.0）。"""
    claims = 0
    for path in paths:
        text = path.read_text(encoding="utf-8")
        stale = COUNTRYINFO_STALE.search(text)
        if stale:
            errors.append(f"{path} 使用过时的 Immich 版本分界（{stale.group(0)}）；核对结果为 {COUNTRYINFO_BOUNDARY}")
        if "改读 countryInfo.txt" in text:
            claims += 1
            if COUNTRYINFO_BOUNDARY not in text:
                errors.append(f"{path} 提到 countryInfo.txt 但未写明分界；应写 {COUNTRYINFO_BOUNDARY}")
    if claims == 0:
        errors.append("没有任何文档声明 Immich 改读 countryInfo.txt 的版本分界，护栏可能已失效")


def check_dataset_member_doc(errors: list[str]) -> None:
    """docs/data-format.md 的归档成员名必须与实现的 DATASET_MEMBER 一致。

    文档曾写成构建期的中间文件名 `dataset.sqlite`，用户照抄会得到一个空库并报
    `no such table: localized_places`。
    """
    from immich_cn.artifact_spec import DATASET_MEMBER

    path = Path("docs/data-format.md")
    doc = path.read_text(encoding="utf-8")
    if f"`{DATASET_MEMBER}`" not in doc:
        errors.append(f"{path} 未用反引号记录数据集归档成员 {DATASET_MEMBER!r}（应写归档内文件名，而不是中间产物名）")
    for name in re.findall(r"sqlite3\s+([^\s\\]+)", doc):
        if name != DATASET_MEMBER:
            errors.append(f"{path} 的 sqlite3 示例使用 {name!r}，与归档成员 {DATASET_MEMBER!r} 不一致")


def check_i18n_asset_documented(paths: list[Path], errors: list[str]) -> None:
    """面向 Release 下载的文档必须说明 i18n 覆盖包是独立资产。

    `immich-cn-i18n-json-v1.zip` 与 geodata zip 分开发布，geodata zip 里没有 `langs/`；
    只下载 geodata 会让 Immich 1.136.0 ~ 3.2.x 缺少国家名覆盖。
    """
    required = {"README.md", "docs/deployment.md"}
    seen: set[str] = set()
    for path in paths:
        text = path.read_text(encoding="utf-8")
        # 同时接受仓库相对路径与绝对路径（便于单元测试直接传入临时文件）
        label = "README.md" if path.name == "README.md" else "docs/deployment.md"
        if "i18n-iso-countries/langs" not in text:
            continue
        if label in required and (path.name == "README.md" or path.as_posix().endswith("docs/deployment.md")):
            seen.add(label)
            if "immich-cn-i18n-json-v1.zip" not in text:
                errors.append(
                    f"{path} 要求挂载 i18n-iso-countries/langs，但未说明需单独下载 immich-cn-i18n-json-v1.zip"
                )
    missing = sorted(required - seen)
    if missing:
        errors.append(f"以下文档未提及 i18n 挂载契约，护栏可能已失效：{'、'.join(missing)}")


def check_geodata_import_wording(paths: list[Path], errors: list[str]) -> None:
    """描述 Immich geodata 重新导入条件时不能写成「按新旧比较」。

    上游 map.repository.ts 的判断是 `geocodingMetadata?.lastUpdate === geodataDate`
    就 return：与上次记录**相等**才跳过，任何不同的值（更新或更旧）都会重新导入。
    """
    stale_phrases = ("比上次导入时间更新", "比上次导入更新", "不新于上次导入时间", "不新于上次导入")
    for path in paths:
        text = path.read_text(encoding="utf-8")
        for phrase in stale_phrases:
            if phrase in text:
                errors.append(
                    f"{path} 使用了不准确的导入条件（{phrase}）；上游是「与上次记录相等则跳过，否则重新导入」"
                )


#: 香港 18 个区议会分区及官方所属区域；缺一个就会让该区地名丢掉「香港岛/九龙/新界」前缀。
HK_DISTRICTS = {
    "中西区": "香港岛",
    "湾仔区": "香港岛",
    "东区": "香港岛",
    "南区": "香港岛",
    "油尖旺区": "九龙",
    "深水埗区": "九龙",
    "九龙城区": "九龙",
    "黄大仙区": "九龙",
    "观塘区": "九龙",
    "葵青区": "新界",
    "荃湾区": "新界",
    "屯门区": "新界",
    "元朗区": "新界",
    "北区": "新界",
    "大埔区": "新界",
    "沙田区": "新界",
    "西贡区": "新界",
    "离岛区": "新界",
}


def check_hk_districts(errors: list[str]) -> None:
    """config/overrides.toml 的 hk_districts 必须覆盖香港 18 区且区域归属正确。"""
    from immich_cn.localization import NameOverrides

    mapping = NameOverrides.load(Path("config/overrides.toml")).hk_districts
    missing = sorted(name for name in HK_DISTRICTS if name not in mapping)
    if missing:
        errors.append(
            f"hk_districts 缺少香港区议会分区：{'、'.join(missing)}（这些区名会丢失「香港岛/九龙/新界」前缀）"
        )
    wrong = sorted(
        f"{name}→{mapping[name]}"
        for name, region in HK_DISTRICTS.items()
        if name in mapping and mapping[name] != region
    )
    if wrong:
        errors.append(f"hk_districts 的区域归属与官方划分不符：{'、'.join(wrong)}")


def check_language_priority_doc(errors: list[str]) -> None:
    """docs/data-sources.md 的中文语言优先级链必须与实现同序。

    这条链决定同一个地名在多个中文别名里选哪一个（zh-Hans 优先于 zh-Hant 等），
    实现是 `localization.LANGUAGE_PRIORITY`；文档抄错或实现被重排都会静默改变选名结果。
    """
    from immich_cn.localization import LANGUAGE_PRIORITY

    path = Path("docs/data-sources.md")
    doc = path.read_text(encoding="utf-8")
    # 链本身可能被抄错顺序（例如首项不再是 zh-Hans），所以不能把首项写死
    chain = r"zh(?:-[A-Za-z]+)*"
    match = re.search(rf"^\s*({chain}(?:\s*>\s*{chain})+)\s*$", doc, re.MULTILINE)
    if match is None:
        errors.append(f"{path} 未列出中文语言优先级链，护栏可能已失效")
        return
    documented = [item.strip().lower() for item in match.group(1).split(">")]
    actual = [item.lower() for item in LANGUAGE_PRIORITY]
    if documented != actual:
        errors.append(f"{path} 的中文语言优先级与实现不一致：文档 {documented}，实现 {actual}")


def check_license_consistency(errors: list[str]) -> None:
    """代码许可声明必须在 LICENSE / pyproject / CITATION / NOTICE / licensing 之间一致。

    代码是 MIT，但数据制品不是；两句话一旦在某一处丢失或改错，会直接影响使用者的
    合规判断（pyproject 的 license 还会进入发布元数据）。
    """
    problems: list[str] = []
    license_text = Path("LICENSE").read_text(encoding="utf-8").lstrip()
    if not license_text.startswith("MIT License"):
        problems.append("LICENSE 不是 MIT 文本")

    pyproject = _pyproject_data()
    py_license = str((pyproject.get("project") or {}).get("license", ""))
    if py_license != "MIT":
        problems.append(f"pyproject.toml 的 license 是 {py_license!r}，不是 MIT")

    cff = re.search(
        r"^license:\s*(\S+)\s*$",
        Path("CITATION.cff").read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    if cff is None or cff.group(1) != "MIT":
        problems.append("CITATION.cff 的 license 不是 MIT")

    # 两处都必须同时给出「代码 MIT」与「数据制品不适用纯 MIT」，用固定措辞避免偶然命中
    for path, phrase in {
        Path("NOTICE"): "并不属于 MIT",
        Path("docs/licensing.md"): "数据制品不适用 MIT",
    }.items():
        text = path.read_text(encoding="utf-8")
        if "MIT" not in text:
            problems.append(f"{path} 未说明 MIT")
        elif phrase not in text:
            problems.append(f"{path} 未说明数据制品不适用纯 MIT（缺少「{phrase}」）")

    if problems:
        errors.append("许可声明不一致：" + "；".join(problems))


def check_version_consistency(errors: list[str]) -> None:
    """项目版本号必须在 pyproject / __init__ / CITATION 三处一致。

    release.yml 只把用户输入的版本与 pyproject 比对；而镜像的 OCI version 取自
    包的 ``__version__``、Release tag 取自输入版本。三者一旦漂移，会出现「tag 是
    3.3.0.2、镜像 OCI version 是 3.3.0.1」这类不一致。
    """
    pyproject = _pyproject_data()
    init_text = Path("src/immich_cn/__init__.py").read_text(encoding="utf-8")
    citation_text = Path("CITATION.cff").read_text(encoding="utf-8")
    init_match = re.search(r'__version__\s*=\s*"([^"]+)"', init_text)
    cff_match = re.search(r"^version:\s*(\S+)\s*$", citation_text, re.MULTILINE)
    versions = {
        "pyproject.toml": str((pyproject.get("project") or {}).get("version", "")),
        "src/immich_cn/__init__.py": init_match.group(1) if init_match else "",
        "CITATION.cff": cff_match.group(1) if cff_match else "",
    }
    if not all(versions.values()):
        errors.append(f"无法从以下文件解析出项目版本号：{versions}")
        return
    if len(set(versions.values())) > 1:
        errors.append("项目版本号不一致：" + "、".join(f"{name}={value}" for name, value in versions.items()))
    for name, value in versions.items():
        if not PROJECT_VERSION_PATTERN.fullmatch(value):
            errors.append(f"{name} 的项目版本 {value!r} 不是四段式 Immich 对齐版本，例如 3.3.0.1")


def check_asset_names(paths: list[Path], errors: list[str]) -> None:
    """文档中的发布资产名必须符合 v4 规范，且不能回退到 legacy 命名。"""
    from immich_cn.artifact_spec import (
        CHECKSUMS_FILE,
        DATASET_FILE,
        I18N_FILE,
        MANIFEST_FILE,
        PATTERNS_FILE,
    )

    allowed = {CHECKSUMS_FILE, DATASET_FILE, I18N_FILE, MANIFEST_FILE, PATTERNS_FILE, *INTERNAL_FILES}
    suffixes = (".zip", ".gz", ".json", ".txt")
    for path in paths:
        text = path.read_text(encoding="utf-8")
        for token in ASSET_TOKEN.findall(text):
            token = token.rstrip("。，,.)")
            if not token.endswith(suffixes):
                continue
            if "<" in token or ">" in token:
                continue
            if token.startswith("immich-cn-geodata-immich-"):
                errors.append(f"{path} 的资产名重复项目命名空间：{token}")
            elif any(legacy in token for legacy in LEGACY_ASSET_PREFIXES):
                errors.append(f"{path} 仍引用 legacy 资产名：{token}")
            elif token in allowed or CANONICAL_GEODATA.fullmatch(token):
                continue
            else:
                errors.append(f"{path} 使用未登记的发布资产名：{token}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)

    sys.path.insert(0, str(Path("src").resolve()))
    doc_files = _expand(DOC_GLOBS)
    code_files = _expand(CODE_GLOBS)
    doc_text = _read(doc_files)
    code_text = _read(code_files)

    errors: list[str] = []
    check_env(doc_text, code_text, errors)
    check_env_defaults(errors)
    check_env_rows_consistent(errors)
    check_cli(doc_text, errors)
    check_cli_coverage(doc_text, errors)
    check_make(doc_text, errors)
    check_make_check_description(errors)
    check_coverage_gate(errors)
    check_langs_mounts(doc_files + _expand(("examples/*.yml",)), errors)
    check_discoverable(errors)
    check_numeric_contracts(errors)
    check_pattern_table(errors)
    check_source_contracts(errors)
    check_module_name_table(errors)
    check_referenced_paths(doc_files, errors)
    check_project_positioning(errors)
    check_readme_dimensions(errors)
    check_readme_doc_index(errors)
    check_markdown_layout(doc_files, errors)
    check_prose_language(doc_files, errors)
    check_china_localization_contract(errors)
    check_documentation_language(errors)
    check_registry_mirror_contract(errors)
    check_security_policy_contract(errors)
    check_immich_integration_contract(errors)
    check_immich_column_contract(errors)
    check_immich_ui_locale_contract(errors)
    check_nginx_upstream_contract(errors)
    check_immich_compose_contract(errors)
    check_timezone_api_contract(errors)
    check_absolute_claims([*doc_files, Path("CITATION.cff")], errors)
    check_process_or_legal_claims([*doc_files, Path("CITATION.cff")], errors)
    check_current_state_docs([*doc_files, *_expand(RENDER_EXTRA_GLOBS)], errors)
    check_independence_guidance(errors)
    check_sla_promises([*doc_files, Path("CITATION.cff")], errors)
    check_markdown_links(doc_files, errors)
    check_manifest_field_docs(errors)
    check_manifest_stats_scope(errors)
    render_files = [*doc_files, *_expand(RENDER_EXTRA_GLOBS)]
    contract_text_files = _expand(CONTRACT_TEXT_GLOBS)
    check_cjk_soft_breaks(render_files, errors)
    check_citation_spacing(errors)
    check_dataset_member_doc(errors)
    check_immich_countryinfo_boundary(render_files, errors)
    check_adm4_coverage_wording(render_files, errors)
    check_i18n_asset_documented(render_files, errors)
    check_version_consistency(errors)
    check_license_consistency(errors)
    check_geodata_import_wording([*render_files, *contract_text_files], errors)
    check_language_priority_doc(errors)
    check_hk_districts(errors)
    check_asset_names(render_files, errors)
    check_image_tag_examples(doc_files, errors)

    for error in errors:
        print(f"[!!] {error}")
    if errors:
        print(f"文档契约检查失败：{len(errors)} 项")
        return 1
    if not args.quiet:
        print(f"文档契约检查通过：{len(doc_files)} 个文档、{len(code_files)} 个实现文件")
    return 0


if __name__ == "__main__":
    sys.exit(main())
