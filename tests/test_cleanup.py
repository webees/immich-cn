from __future__ import annotations

import hashlib
import io
import json
import urllib.error
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from scripts.cleanup import (
    CleanupError,
    CleanupPlan,
    CleanupSettings,
    GitHubClient,
    Inventory,
    PackageVersionRecord,
    ReleaseRecord,
    RunRecord,
    _github_token,
    _prune_legacy_assets,
    _prune_release_assets,
    _prune_superseded_versions,
    _verify_release_assets,
    apply_plan,
    build_plan,
    print_plan,
    select_legacy_assets,
    select_package_versions,
    select_releases,
    select_runs,
    select_stale_assets,
    select_superseded_versions,
)

#: v4 迁移前发布、因而残留在 auto-release 上的旧资产名（2026-10-07 实测 21 个）。
PRE_V4_ASSETS = (
    "dataset.sqlite.zip",
    "geodata.zip",
    "geodata_admin_2.zip",
    "geodata_admin_3.zip",
    "geodata_admin_4.zip",
    "geodata_full.zip",
    "i18n-iso-countries.zip",
    "manifest.json",
    "patterns.tsv.gz",
    "SHA256SUMS",
)


def _write_prune_dist(root: Path, files: tuple[str, ...], *, manifest_files: tuple[str, ...] | None = None) -> None:
    """为 Release 资产回收测试构造带 manifest 与 checksums 的本地 dist。"""
    for name in files:
        (root / name).write_bytes(f"content:{name}".encode())
    declared = manifest_files or files
    manifest_name = "immich-cn-manifest-json-v1.json"
    checksums_name = "immich-cn-checksums-sha256-v1.txt"
    manifest = {
        "artifactSpecVersion": 4,
        "assets": [{"file": name} for name in declared],
    }
    (root / manifest_name).write_text(json.dumps(manifest), encoding="utf-8")
    checksum_names = [*declared, manifest_name]
    (root / checksums_name).write_text(
        "".join(f"{hashlib.sha256(name.encode()).hexdigest()}  {name}\n" for name in checksum_names),
        encoding="utf-8",
    )


class FakeResponse:
    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def read(self) -> bytes:
        return b"{}"


def at(days_ago: int) -> datetime:
    return datetime(2026, 10, 7, tzinfo=UTC) - timedelta(days=days_ago)


def test_cleanup_settings_rejects_non_positive_values() -> None:
    with pytest.raises(CleanupError, match="release_retention"):
        CleanupSettings(0, 30, 20, 20, False).validate()
    with pytest.raises(CleanupError, match="package_retention"):
        CleanupSettings(14, 30, 20, 0, False).validate()


def test_cleanup_accepts_gh_token_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """仓库工作流常用 GH_TOKEN，脚本也必须接受它。"""
    monkeypatch.delenv("PACKAGE_ADMIN_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setenv("GH_TOKEN", "gh-token")
    assert _github_token() == "gh-token"


def test_release_cleanup_preserves_stable_versions_auto_and_latest_snapshots() -> None:
    releases = [
        ReleaseRecord(1, "v1.0.4", at(1)),
        ReleaseRecord(2, "auto-release", at(2)),
        ReleaseRecord(3, "data-2026-10-07", at(1)),
        ReleaseRecord(4, "data-2026-10-06", at(2)),
        ReleaseRecord(5, "data-2026-10-05", at(3)),
        ReleaseRecord(6, "v3.3.0.1", at(3)),
    ]

    selected = select_releases(releases, retention=2, prune_all=False)

    assert [release.tag_name for release in selected] == ["data-2026-10-05"]


def test_release_cleanup_prune_all_keeps_only_newest_snapshot() -> None:
    releases = [
        ReleaseRecord(1, "v1.0.4", at(1)),
        ReleaseRecord(2, "auto-release", at(2)),
        ReleaseRecord(3, "data-2026-10-07", at(1)),
        ReleaseRecord(4, "data-2026-10-06", at(2)),
        ReleaseRecord(5, "v3.3.0.1", at(3)),
    ]

    selected = select_releases(releases, retention=14, prune_all=True)

    assert [release.tag_name for release in selected] == ["data-2026-10-06"]


def test_select_legacy_assets_requires_canonical_replacement() -> None:
    """只有同一发布已有规范 v4 资产时，旧命名资产才可自动删除。"""
    canonical = "immich-cn-geodata-admin2-default-v1.zip"
    deletable, manual = select_legacy_assets([(1, "geodata.zip"), (2, canonical)])
    assert deletable == [(1, "geodata.zip")]
    assert manual == []

    deletable, manual = select_legacy_assets([(1, "geodata.zip")])
    assert deletable == []
    assert manual == [(1, "geodata.zip")]

    deletable, manual = select_legacy_assets([(1, "geodata.zip")], canonical_available=True)
    assert deletable == [(1, "geodata.zip")]
    assert manual == []


def test_prune_legacy_assets_apply_deletes_only_safe_assets() -> None:
    """执行模式只删除有规范替代品的旧资产，并保留缺少替代品的历史发布。"""
    deleted: list[int] = []

    class _Client:
        def list_releases(self) -> list[ReleaseRecord]:
            return [ReleaseRecord(1, "v1.0.0", at(1)), ReleaseRecord(2, "v1.0.4", at(0))]

        def release_assets(self, tag: str) -> list[tuple[int, str]]:
            if tag == "v1.0.0":
                return [(10, "geodata.zip")]
            return [(20, "geodata.zip"), (21, "immich-cn-geodata-admin2-default-v1.zip")]

        def delete_release_asset(self, asset_id: int) -> None:
            deleted.append(asset_id)

    args = SimpleNamespace(apply=True)
    assert _prune_legacy_assets(_Client(), args) == 0
    assert deleted == [10, 20]


def test_prune_legacy_assets_rejects_empty_inventory() -> None:
    """空 Release 列表不能当成「没有旧资产」并报告成功。"""

    class _Client:
        def list_releases(self) -> list[ReleaseRecord]:
            return []

        def release_assets(self, tag: str) -> list[tuple[int, str]]:
            raise AssertionError(tag)

    with pytest.raises(CleanupError, match="Release 列表返回 0"):
        _prune_legacy_assets(_Client(), SimpleNamespace(apply=False))


def test_select_superseded_versions_requires_aligned_replacement() -> None:
    """三段式旧版本只有在同一个包里已有四段式 Immich 对齐版本时才可回收。"""
    legacy = [PackageVersionRecord(1, at(1), ("1.0.4",)), PackageVersionRecord(2, at(2), ("1.0.3",))]
    aligned = PackageVersionRecord(3, at(0), ("3.3.0.1",))

    deletable, manual = select_superseded_versions([*legacy, aligned])
    assert [version.id for version in deletable] == [2, 1]  # 按创建时间升序
    assert manual == []

    deletable, manual = select_superseded_versions(legacy)
    assert deletable == []
    assert [version.id for version in manual] == [2, 1]

    # 带 latest / release / 日期 / sha / sha256-* 或多标签的版本一律不动
    others = [
        PackageVersionRecord(4, at(0), ("latest",)),
        PackageVersionRecord(5, at(0), ("2026-10-08",)),
        PackageVersionRecord(6, at(0), ("sha-abc1234",)),
        PackageVersionRecord(7, at(0), ("sha256-abc",)),
        PackageVersionRecord(8, at(0), ("1.0.4", "3.3.0.1")),
        PackageVersionRecord(9, at(0), ()),
    ]
    assert select_superseded_versions(others) == ([], [])

    # 三段式版本与它对应的控制面提交标签同挂在一个版本上：这种组合可回收
    with_control = [PackageVersionRecord(10, at(1), ("1.0.4", "sha-c7a758f")), aligned]
    deletable, manual = select_superseded_versions(with_control)
    assert [version.id for version in deletable] == [10]
    assert manual == []


def test_prune_superseded_versions_apply_deletes_only_when_aligned_exists() -> None:
    """执行模式只在已有四段式替代品的包里删除三段式版本，缺替代品的包只报告。"""
    deleted: list[tuple[str, int]] = []

    class _Client:
        def list_package_versions(self, package: str) -> list[PackageVersionRecord]:
            if package == "immich-cn":
                return [PackageVersionRecord(1, at(1), ("1.0.4",)), PackageVersionRecord(2, at(0), ("3.3.0.1",))]
            return [PackageVersionRecord(3, at(1), ("1.0.4",))]

        def delete_package_version(self, package: str, version: PackageVersionRecord) -> None:
            deleted.append((package, version.id))

    args = SimpleNamespace(apply=True)
    assert _prune_superseded_versions(_Client(), args) == 0
    assert deleted == [("immich-cn", 1)]


def test_prune_superseded_versions_reports_shielded_legacy_tags(capsys: pytest.CaptureFixture[str]) -> None:
    """带三段式标签但同时带其它标签的版本要显式说明被保留，否则「0 个」不可解释。"""

    class _Client:
        def list_package_versions(self, package: str) -> list[PackageVersionRecord]:
            if package == "immich-cn":
                return [PackageVersionRecord(1, at(1), ("1.0.4", "latest"))]
            return [PackageVersionRecord(2, at(1), ("latest",))]

    args = SimpleNamespace(apply=False)
    assert _prune_superseded_versions(_Client(), args) == 0
    out = capsys.readouterr().out
    assert "同时带其它标签，按保守规则保留" in out
    assert "1.0.4, latest" in out


def test_prune_superseded_versions_rejects_empty_inventory() -> None:
    """空版本列表不能当成「没有三段式旧版本」并报告成功。"""

    class _Client:
        def list_package_versions(self, package: str) -> list[PackageVersionRecord]:
            del package
            return []

    with pytest.raises(CleanupError, match="返回 0 个版本"):
        _prune_superseded_versions(_Client(), SimpleNamespace(apply=False, allow_empty_packages=False))

    assert _prune_superseded_versions(_Client(), SimpleNamespace(apply=False, allow_empty_packages=True)) == 0


def test_run_cleanup_preserves_cutoff_latest_per_workflow_protected_and_current() -> None:
    runs = [
        RunRecord(1, "CI", "completed", at(0), "sha-current"),
        RunRecord(2, "CI", "completed", at(1), "sha-old"),
        RunRecord(3, "CI", "completed", at(20), "sha-protected"),
        RunRecord(4, "CI", "completed", at(40), "sha-delete"),
        RunRecord(5, "Release", "completed", at(50), "sha-delete-2"),
        RunRecord(6, "CI", "in_progress", at(60), "sha-active"),
        RunRecord(7, "Release", "completed", at(0), "sha-release-latest"),
    ]

    selected = select_runs(
        runs,
        cutoff=at(7),
        keep_per_workflow=1,
        protected_shas={"sha-protected"},
        current_run_id=1,
        prune_all=False,
    )

    assert {run.id for run in selected} == {4, 5}


def test_run_cleanup_prune_all_keeps_one_per_workflow() -> None:
    runs = [
        RunRecord(1, "CI", "completed", at(0), "a"),
        RunRecord(2, "CI", "completed", at(10), "b"),
        RunRecord(3, "Release", "completed", at(11), "c"),
        RunRecord(4, "Release", "completed", at(12), "d"),
        RunRecord(5, "CI", "completed", at(1), "recent-extra"),
    ]

    selected = select_runs(
        runs,
        cutoff=at(7),
        keep_per_workflow=20,
        protected_shas=set(),
        current_run_id=None,
        prune_all=True,
    )

    assert {run.id for run in selected} == {2, 4, 5}


def test_run_cleanup_prune_all_keeps_current_and_protected() -> None:
    runs = [
        RunRecord(1, "CI", "completed", at(0), "current"),
        RunRecord(2, "CI", "completed", at(1), "protected"),
        RunRecord(3, "CI", "completed", at(2), "delete"),
    ]

    selected = select_runs(
        runs,
        cutoff=at(7),
        keep_per_workflow=1,
        protected_shas={"protected"},
        current_run_id=1,
        prune_all=True,
    )

    assert {run.id for run in selected} == {3}


def test_package_cleanup_preserves_stable_versions_and_recent_versions() -> None:
    versions = [
        PackageVersionRecord(1, at(1), ("v1.0.4",)),
        PackageVersionRecord(2, at(2), ("latest",)),
        PackageVersionRecord(3, at(3), ("release",)),
        PackageVersionRecord(4, at(4), ("2026-10-07",)),
        PackageVersionRecord(5, at(5), ("2026-10-06",)),
        PackageVersionRecord(6, at(6), ("2026-10-05",)),
        PackageVersionRecord(7, at(7), ("v3.3.0.1",)),
    ]

    selected = select_package_versions(versions, retention=2, prune_all=False)

    assert [version.id for version in selected] == [6]


def test_package_cleanup_prune_all_keeps_protected_and_newest_version() -> None:
    versions = [
        PackageVersionRecord(1, at(1), ("v1.0.4",)),
        PackageVersionRecord(2, at(2), ("latest",)),
        PackageVersionRecord(3, at(3), ("2026-10-07",)),
        PackageVersionRecord(4, at(4), ("2026-10-06",)),
        PackageVersionRecord(5, at(5), ("v3.3.0.1",)),
    ]

    selected = select_package_versions(versions, retention=20, prune_all=True)

    assert [version.id for version in selected] == [4]


def test_package_cleanup_never_deletes_untagged_child_manifests() -> None:
    versions = [
        PackageVersionRecord(1, at(1), ("v1.0.4",)),
        PackageVersionRecord(2, at(2), ("latest",)),
        PackageVersionRecord(3, at(3), ("2026-10-07",)),
        PackageVersionRecord(4, at(4), ()),
        PackageVersionRecord(5, at(5), ()),
        PackageVersionRecord(6, at(6), ("2026-10-06",)),
    ]

    selected = select_package_versions(versions, retention=1, prune_all=True)

    assert [version.id for version in selected] == [6]


def test_package_cleanup_protects_digest_like_tags() -> None:
    """sha256-* / sha256:* 可能指向 attestation 或索引，不能按普通 tag 删除。"""
    versions = [
        PackageVersionRecord(1, at(1), ("sha256-abc",)),
        PackageVersionRecord(2, at(2), ("sha256:def",)),
        PackageVersionRecord(3, at(3), ("2026-10-07",)),
        PackageVersionRecord(4, at(4), ("2026-10-06",)),
    ]

    selected = select_package_versions(versions, retention=1, prune_all=True)

    assert [version.id for version in selected] == [4]


class _PlanClient:
    """build_plan 只依赖这四个方法。"""

    def __init__(self, package_versions: dict[str, list[PackageVersionRecord]]) -> None:
        self.package_versions = package_versions

    def list_releases(self) -> list[ReleaseRecord]:
        return [ReleaseRecord(1, "auto-release", at(1)), ReleaseRecord(2, "data-2026-10-07", at(1))]

    def commit_sha_for_tag(self, tag: str) -> str:
        del tag
        return ""

    def list_runs(self) -> list[RunRecord]:
        return [RunRecord(1, "CI", "completed", at(0), "sha", "success", "push")]

    def list_package_versions(self, package: str) -> list[PackageVersionRecord]:
        return list(self.package_versions.get(package, []))


def test_build_plan_reports_observed_inventory() -> None:
    """「0 待删除」必须附带真实读到的数量，否则无法区分空列表与没有可删项。"""
    client = _PlanClient(
        {
            "immich-cn": [PackageVersionRecord(1, at(1), ("latest",))],
            "immich-cn-server": [PackageVersionRecord(2, at(1), ("release",))],
        }
    )

    plan = build_plan(client, CleanupSettings(3, 30, 20, 20, False))

    assert plan.inventory.releases == 2
    assert plan.inventory.runs == 1
    assert plan.inventory.package_versions == {"immich-cn": 1, "immich-cn-server": 1}
    assert "immich-cn=1" in plan.inventory.describe()


def test_build_plan_rejects_empty_release_inventory() -> None:
    """Release 列表为空时不能继续生成清理计划。"""

    class _Client:
        def list_releases(self) -> list[ReleaseRecord]:
            return []

        def commit_sha_for_tag(self, tag: str) -> str:
            raise AssertionError(tag)

        def list_runs(self) -> list[RunRecord]:
            raise AssertionError("空 Release 列表后不应继续读取其它清单")

        def list_package_versions(self, package: str) -> list[PackageVersionRecord]:
            raise AssertionError(package)

    with pytest.raises(CleanupError, match="Release 列表返回 0"):
        build_plan(_Client(), CleanupSettings(3, 30, 20, 20, False))


def test_build_plan_rejects_empty_package_inventory() -> None:
    """读到空版本列表时必须失败，而不是打印「0 待删除」然后绿灯。"""
    client = _PlanClient({"immich-cn": [], "immich-cn-server": [PackageVersionRecord(2, at(1), ("release",))]})

    with pytest.raises(CleanupError, match="返回 0 个版本"):
        build_plan(client, CleanupSettings(3, 30, 20, 20, False))


def test_build_plan_allows_empty_package_inventory_when_opted_in() -> None:
    """包确实尚未创建时，显式开关可以放行，但不会让这个状态变成默认通过。"""
    client = _PlanClient({"immich-cn": [], "immich-cn-server": []})

    plan = build_plan(client, CleanupSettings(3, 30, 20, 20, False), allow_empty_packages=True)

    assert plan.package_versions == {"immich-cn": (), "immich-cn-server": ()}
    assert plan.total == 0


def test_print_plan_reports_inventory_even_with_nothing_to_delete(capsys: pytest.CaptureFixture[str]) -> None:
    client = _PlanClient({"immich-cn": [], "immich-cn-server": []})
    plan = build_plan(client, CleanupSettings(3, 30, 20, 20, False), allow_empty_packages=True)

    print_plan(plan, apply=False)

    output = capsys.readouterr().out
    assert "[DRY-RUN] 观察到 Release 2 个" in output
    assert "GHCR 版本 immich-cn=0、immich-cn-server=0" in output
    assert "[DRY-RUN] 待删除 Release：0" in output


def test_apply_plan_continues_after_individual_failure() -> None:
    """一个删除失败不能阻断其他 release/package 的清理。"""
    deleted: list[str] = []

    class _Client:
        def delete_run(self, run: RunRecord) -> None:
            deleted.append(f"run:{run.id}")

        def delete_release(self, release: ReleaseRecord) -> None:
            if release.tag_name == "bad":
                raise CleanupError("HTTP 500")
            deleted.append(f"release:{release.tag_name}")

        def delete_package_version(self, package: str, version: PackageVersionRecord) -> None:
            deleted.append(f"package:{package}:{version.id}")

    plan = CleanupPlan(
        releases=(
            ReleaseRecord(1, "bad", at(1)),
            ReleaseRecord(2, "good", at(2)),
        ),
        runs=(),
        package_versions={
            "immich-cn": (
                PackageVersionRecord(10, at(1), ("sha-abc",)),
                PackageVersionRecord(11, at(2), ("sha-def",)),
            )
        },
        inventory=Inventory(releases=2, runs=0, package_versions={"immich-cn": 2}),
    )

    with pytest.raises(CleanupError, match="清理部分失败：1 项"):
        apply_plan(_Client(), plan)

    assert deleted == ["release:good", "package:immich-cn:10", "package:immich-cn:11"]


def test_github_client_retries_transient_http_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts: list[int] = []

    def fake_urlopen(request: Any, timeout: float) -> FakeResponse:
        attempts.append(1)
        if len(attempts) < 3:
            raise urllib.error.HTTPError(request.full_url, 500, "transient", {}, io.BytesIO(b""))
        return FakeResponse()

    monkeypatch.setattr("scripts.cleanup.urllib.request.urlopen", fake_urlopen)
    monkeypatch.setattr("scripts.cleanup.time.sleep", lambda _seconds: None)

    client = GitHubClient("webees/immich-cn", "token")
    assert client._request("GET", "/x") == {}
    assert len(attempts) == 3


def test_github_client_rejects_expired_token_without_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    """过期/无效令牌必须立即失败，不能靠重试掩盖 401。"""
    attempts: list[int] = []

    def fake_urlopen(request: Any, timeout: float) -> FakeResponse:
        attempts.append(1)
        raise urllib.error.HTTPError(
            request.full_url,
            401,
            "Unauthorized",
            {},
            io.BytesIO(b'{"message":"Bad credentials"}'),
        )

    monkeypatch.setattr("scripts.cleanup.urllib.request.urlopen", fake_urlopen)
    client = GitHubClient("webees/immich-cn", "expired-token")

    with pytest.raises(CleanupError, match="HTTP 401"):
        client._request("GET", "/repos/webees/immich-cn")
    assert len(attempts) == 1


def test_github_client_allows_not_found_for_idempotent_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(request: Any, timeout: float) -> FakeResponse:
        raise urllib.error.HTTPError(request.full_url, 404, "gone", {}, io.BytesIO(b""))

    monkeypatch.setattr("scripts.cleanup.urllib.request.urlopen", fake_urlopen)
    client = GitHubClient("webees/immich-cn", "token")
    assert client._request("DELETE", "/x", allow_not_found=True) is None


def test_github_client_list_paginates_until_short_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """`_list` 必须按「页面是否满 100 条」继续翻页；只看第一页会静默截断所有列表。

    这个客户端支撑清理、更新监控与 pin 校验的全部列表读取，截断会让保留策略悄悄失效。
    """

    class BodyResponse:
        def __init__(self, body: bytes) -> None:
            self._body = body

        def __enter__(self) -> BodyResponse:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def read(self) -> bytes:
            return self._body

    requested: list[str] = []

    def fake_urlopen(request: Any, timeout: float) -> BodyResponse:
        requested.append(request.full_url)
        ids = range(100, 102) if "page=2" in request.full_url else range(100)
        return BodyResponse(json.dumps([{"id": index} for index in ids]).encode())

    monkeypatch.setattr("scripts.cleanup.urllib.request.urlopen", fake_urlopen)
    client = GitHubClient("webees/immich-cn", "token")

    items = client._list("/repos/webees/immich-cn/releases")

    assert [item["id"] for item in items] == list(range(102))
    assert len(requested) == 2
    assert "page=1" in requested[0]
    assert "page=2" in requested[1]


def test_select_stale_assets_keeps_current_dist_and_drops_pre_v4_names() -> None:
    """按 dist 清单回收：只保留本次构建的 canonical 资产。"""
    keep = {"immich-cn-geodata-admin2-default-v1.zip", "immich-cn-manifest-json-v1.json"}
    assets = [(index, name) for index, name in enumerate([*sorted(keep), *PRE_V4_ASSETS], start=1)]

    stale = select_stale_assets(assets, keep)

    assert [name for _, name in stale] == sorted(PRE_V4_ASSETS)
    assert not (keep & {name for _, name in stale})


def test_prune_release_assets_refuses_empty_dist(tmp_path: Path) -> None:
    """空清单无法判断该删什么，必须拒绝，避免误删整个 Release。"""

    class _Client:
        def release_assets(self, tag: str) -> list[tuple[int, str]]:
            raise AssertionError("空清单时不应访问 API")

    args = SimpleNamespace(dist_dir=tmp_path, prune_release_assets="auto-release", apply=True)
    with pytest.raises(CleanupError, match="拒绝使用空清单"):
        _prune_release_assets(_Client(), args)


def test_prune_release_assets_refuses_disjoint_manifest(tmp_path: Path) -> None:
    """清单与 Release 资产无交集时拒绝删除（疑似命名方案不一致或清单来源错误）。"""
    (tmp_path / "something-else.zip").write_bytes(b"x")

    class _Client:
        def release_assets(self, tag: str) -> list[tuple[int, str]]:
            return [(1, "immich-cn-geodata-admin2-default-v1.zip")]

    args = SimpleNamespace(dist_dir=tmp_path, prune_release_assets="auto-release", apply=True)
    with pytest.raises(CleanupError, match="没有任何交集"):
        _prune_release_assets(_Client(), args)


def test_prune_release_assets_continues_after_individual_failure(tmp_path: Path) -> None:
    """单个 Release 资产删除失败时仍要尝试后续资产，最后统一报错。"""
    _write_prune_dist(tmp_path, ("keep.zip",))
    deleted: list[int] = []

    class _Client:
        def release_assets(self, tag: str) -> list[tuple[int, str]]:
            return [(1, "keep.zip"), (2, "bad.zip"), (3, "later.zip")]

        def delete_release_asset(self, asset_id: int) -> None:
            if asset_id == 2:
                raise CleanupError("HTTP 500")
            deleted.append(asset_id)

    args = SimpleNamespace(dist_dir=tmp_path, prune_release_assets="auto-release", apply=True)
    with pytest.raises(CleanupError, match="资产清理部分失败：1 项"):
        _prune_release_assets(_Client(), args)

    assert deleted == [3]


def test_prune_release_assets_refuses_partial_manifest(tmp_path: Path) -> None:
    """本地 manifest 登记了完整制品但 dist 缺文件时，必须拒绝删除远端资产。"""
    present = (
        "immich-cn-dataset-sqlite-v1.zip",
        "immich-cn-i18n-json-v1.zip",
        "immich-cn-patterns-tsv-v1.gz",
    )
    missing = (
        "immich-cn-geodata-admin2-default-v1.zip",
        "immich-cn-geodata-admin2-full-v1.zip",
    )
    _write_prune_dist(tmp_path, present, manifest_files=(*present, *missing))
    remote = [
        *present,
        *missing,
        "immich-cn-manifest-json-v1.json",
        "immich-cn-checksums-sha256-v1.txt",
    ]
    deleted: list[int] = []

    class _Client:
        def release_assets(self, tag: str) -> list[tuple[int, str]]:
            return [(index, name) for index, name in enumerate(remote, start=1)]

        def delete_release_asset(self, asset_id: int) -> None:
            deleted.append(asset_id)

    args = SimpleNamespace(dist_dir=tmp_path, prune_release_assets="auto-release", apply=True)
    with pytest.raises(CleanupError, match="拒绝删除 Release 资产"):
        _prune_release_assets(_Client(), args)

    assert deleted == []


def test_release_asset_digests_preserves_duplicate_names(monkeypatch: pytest.MonkeyPatch) -> None:
    """API payload 中的同名资产必须全部保留，不能被映射折叠。"""
    client = GitHubClient("webees/immich-cn", "token")
    monkeypatch.setattr(
        client,
        "_release_asset_payloads",
        lambda _tag: [{"name": "same.zip", "digest": "sha256:first"}, {"name": "same.zip"}],
    )

    assert client.release_asset_digests("auto-release") == [("same.zip", "sha256:first"), ("same.zip", "")]


def test_verify_release_assets_requires_exact_match(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """发布后 reconciliation 必须同时拒绝缺失和多余资产。"""
    (tmp_path / "expected.zip").write_bytes(b"x")

    class _Client:
        def __init__(self, names: list[str]) -> None:
            self.names = names

        def release_asset_digests(self, tag: str) -> list[tuple[str, str]]:
            expected = "sha256:" + hashlib.sha256(b"x").hexdigest()
            placeholder = "sha256:" + "0" * 64
            return [(name, expected if name == "expected.zip" else placeholder) for name in self.names]

    args = SimpleNamespace(dist_dir=tmp_path, verify_release_assets="auto-release")
    assert _verify_release_assets(_Client(["expected.zip"]), args) == 0

    assert _verify_release_assets(_Client(["expected.zip", "legacy.zip"]), args) == 1
    assert "extra: legacy.zip" in capsys.readouterr().err

    assert _verify_release_assets(_Client(["other.zip"]), args) == 1
    error = capsys.readouterr().err
    assert "missing: expected.zip" in error
    assert "extra: other.zip" in error


def test_verify_release_assets_rejects_same_name_content_mismatch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """同名资产仍须校验内容摘要，避免损坏或陈旧文件被当成本次发布。"""
    (tmp_path / "expected.zip").write_bytes(b"this build")

    class _Client:
        def release_asset_digests(self, tag: str) -> list[tuple[str, str]]:
            return [("expected.zip", "sha256:" + "0" * 64)]

    args = SimpleNamespace(dist_dir=tmp_path, verify_release_assets="auto-release")

    assert _verify_release_assets(_Client(), args) == 1
    error = capsys.readouterr().err
    assert "摘要不一致" in error
    assert "expected.zip" in error


def test_verify_release_assets_rejects_missing_or_malformed_digest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """远端缺少合法 SHA-256 摘要时必须失败，不能退化为只比对文件名。"""
    (tmp_path / "expected.zip").write_bytes(b"x")

    class _Client:
        def __init__(self, digest: str) -> None:
            self.digest = digest

        def release_asset_digests(self, tag: str) -> list[tuple[str, str]]:
            return [("expected.zip", self.digest)]

    args = SimpleNamespace(dist_dir=tmp_path, verify_release_assets="auto-release")

    for digest in ("", "sha256:abc"):
        assert _verify_release_assets(_Client(digest), args) == 1
        assert "摘要缺失或格式无效" in capsys.readouterr().err


def test_verify_release_assets_rejects_duplicate_remote_names(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """同名远端资产必须保留全部条目，避免字典折叠后掩盖重复上传。"""
    content = b"x"
    (tmp_path / "expected.zip").write_bytes(content)
    digest = "sha256:" + hashlib.sha256(content).hexdigest()

    class _Client:
        def release_asset_digests(self, tag: str) -> list[tuple[str, str]]:
            return [("expected.zip", "sha256:" + "0" * 64), ("expected.zip", digest)]

    args = SimpleNamespace(dist_dir=tmp_path, verify_release_assets="auto-release")

    assert _verify_release_assets(_Client(), args) == 1
    error = capsys.readouterr().err
    assert "duplicate" in error
    assert "expected.zip（远端 2 个）" in error
