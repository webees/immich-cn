"""只读核对滚动版与最近发布的数据快照，使用 GitHub 已计算的资产摘要。"""

from __future__ import annotations

import hashlib
import os
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from immich_cn.artifact_spec import (
    CHECKSUMS_FILE,
    DATASET_FILE,
    I18N_FILE,
    MANIFEST_FILE,
    PATTERNS_FILE,
    canonical_filename,
)
from immich_cn.settings import DEFAULT_PATTERNS
from scripts.cleanup import CleanupError, GitHubClient


def expected_assets() -> set[str]:
    fixed = {CHECKSUMS_FILE, DATASET_FILE, I18N_FILE, MANIFEST_FILE, PATTERNS_FILE}
    return fixed | {canonical_filename(pattern, full) for pattern in DEFAULT_PATTERNS for full in (False, True)}


def asset_errors(release: dict[str, Any]) -> list[str]:
    tag = release["tag_name"]
    assets = release.get("assets")
    if not isinstance(assets, list):
        raise CleanupError(f"无法读取 {tag} 的资产列表")
    digests: dict[str, str] = {}
    expected = expected_assets()
    for asset in assets:
        name = asset.get("name")
        digest = asset.get("digest")
        if name not in expected or name in digests:
            return [f"{tag} 含额外或重复的资产"]
        if asset.get("state") != "uploaded" or asset.get("size", 0) <= 0:
            return [f"{tag} 未完整上传 {name}"]
        if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            return [f"{tag} 的 {name} 缺少有效 SHA-256"]
        digests[name] = digest.removeprefix("sha256:")
    missing = expected - digests.keys()
    if missing:
        return [f"{tag} 缺少 {len(missing)} 项资产（含 {min(missing)}）"]

    # 按 packaging._write_checksums 的顺序和换行复算校验和文件本身的摘要。
    checksum = digests.pop(CHECKSUMS_FILE)
    content = "".join(f"{digest}  {name}\n" for name, digest in sorted(digests.items()))
    if hashlib.sha256(content.encode()).hexdigest() != checksum:
        return [f"{tag} 的资产摘要与 {CHECKSUMS_FILE} 不一致"]
    return []


def release_errors(releases: list[dict[str, Any]]) -> list[str]:
    published = [r for r in releases if r.get("published_at") and not r.get("draft") and not r.get("prerelease")]
    rolling = next((r for r in published if r["tag_name"] == "auto-release"), None)
    snapshots = [r for r in published if re.fullmatch(r"data-\d{4}-\d{2}-\d{2}(?:-sha-[0-9a-f]{7,40})?", r["tag_name"])]
    errors = asset_errors(rolling) if rolling else ["缺少公开的 auto-release"]
    if snapshots:
        errors.extend(asset_errors(max(snapshots, key=lambda r: (r["published_at"], r.get("id", 0)))))
    else:
        errors.append("缺少公开的 data-* 快照")
    return errors


def main() -> int:
    try:
        client = GitHubClient(os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_TOKEN"])
        errors = release_errors(client.release_payloads())
        # upload --clobber 期间会短暂缺件。暂缓判断，既不告警也不关闭未恢复的告警。
        cutoff = datetime.now(UTC) - timedelta(hours=3)
        pending = bool(errors) and any(
            run.status == "in_progress" and run.created_at >= cutoff
            for run in client.list_workflow_runs("update-data.yml")
        )
    except (CleanupError, KeyError, ValueError) as error:
        print(f"::error::无法检查发布资产：{error}", file=sys.stderr)
        return 2

    state = "pending" if pending else "invalid_assets" if errors else "ok"
    detail = "；".join(errors) or f"滚动版和最新快照各 {len(expected_assets())} 项资产通过摘要校验"
    print(f"{state}: {detail}")
    if path := os.environ.get("GITHUB_OUTPUT"):
        with Path(path).open("a", encoding="utf-8") as handle:
            handle.write(f"state={state}\ndetail={detail}\n")
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(path).open("a", encoding="utf-8") as handle:
            handle.write(f"## 发布资产 ({state})\n\n{detail}\n")
    return int(state == "invalid_assets")


if __name__ == "__main__":
    sys.exit(main())
