"""离线执行发布和告警步骤，外部命令仅使用本地替身。"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from scripts import check_update_freshness
from scripts.cleanup import GitHubClient

from immich_cn.artifact_spec import CHECKSUMS_FILE

ROOT = Path(__file__).resolve().parents[1]


def workflow_step(workflow: str, name: str) -> str:
    spec = yaml.safe_load((ROOT / ".github" / "workflows" / f"{workflow}.yml").read_text(encoding="utf-8"))
    return next(s["run"] for job in spec["jobs"].values() for s in job.get("steps", []) if s.get("name") == name)


def run_step(tmp_path: Path, script: str, **env: str) -> subprocess.CompletedProcess[str]:
    (tmp_path / "scripts").symlink_to(ROOT / "scripts")
    return subprocess.run(
        ["bash", "-eo", "pipefail", "-c", script],
        cwd=tmp_path,
        env={
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "GITHUB_REPOSITORY": "webees/immich-cn",
            "GITHUB_SERVER_URL": "https://github.com",
            **env,
        },
        text=True,
        capture_output=True,
        timeout=15,
    )


@pytest.mark.parametrize(
    ("scenario", "expected_operations", "succeeds"),
    [
        ("existing", ["list", "upload:a", "upload:b", "upload:b", "edit"], True),
        ("missing", ["list", "create-draft", "upload:a", "upload:b", "edit"], True),
        ("read-error", ["list"] * 3, False),
        ("upload-error", ["list", "upload:a", "upload:b"], False),
        ("persistent-500", ["list", "upload:a", "upload:b", "upload:b", "upload:b"], False),
    ],
)
def test_rolling_release_uploads(tmp_path: Path, scenario: str, expected_operations: list[str], succeeds: bool) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    for name in ("a", "b"):
        (dist / name).write_text(name, encoding="utf-8")
    gh = tmp_path / "gh"
    gh.write_text(
        """#!/usr/bin/env bash
set -eu
case "$1 $2" in
  "api --paginate")
    echo list >> calls
    if [[ "$SCENARIO" == read-error ]]; then echo 'gh: HTTP 503' >&2; exit 1; fi
    if [[ "$SCENARIO" != missing ]]; then echo 123; fi ;;
  "release create")
    [[ "$3" == auto-release && " $* " == *' --draft '* ]]
    echo create-draft >> calls ;;
  "release upload")
    [[ "$3" == auto-release && " $* " == *' --clobber '* && -f "$4" ]]
    echo "upload:${4##*/}" >> calls
    if [[ "$4" == dist/b ]]; then
      case "$SCENARIO" in
        existing) if [[ ! -e recovered ]]; then touch recovered; echo 'HTTP 500' >&2; exit 1; fi ;;
        upload-error) echo 'HTTP 403' >&2; exit 1 ;;
        persistent-500) echo 'HTTP 500' >&2; exit 1 ;;
      esac
    fi ;;
  "release edit")
    [[ "$3" == auto-release && " $* " == *' --draft=false '* ]]
    echo edit >> calls ;;
  *) exit 2 ;;
esac
""",
        encoding="utf-8",
    )
    gh.chmod(0o755)
    result = run_step(
        tmp_path,
        workflow_step("update-data", "更新滚动 Release（auto-release）"),
        SCENARIO=scenario,
        DATE="2026-12-31",
        NETWORK_RETRY_BASE_DELAY_SECONDS="0",
    )
    assert (result.returncode == 0) == succeeds, result.stderr
    assert (tmp_path / "calls").read_text(encoding="utf-8").splitlines() == expected_operations


def test_ci_python_check_uses_one_version() -> None:
    spec = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    job = spec["jobs"]["python"]

    assert "strategy" not in job
    assert job["name"] == "静态检查与单元测试 (Python 3.12)"
    setup = next(step for step in job["steps"] if str(step.get("uses", "")).startswith("actions/setup-python@"))
    assert setup["with"]["python-version"] == "3.12"


@pytest.mark.parametrize("target", ["按最终摘要冒烟验证数据镜像", "按最终摘要冒烟验证 Immich 覆盖镜像"])
def test_smoke_pull_recovers_once(tmp_path: Path, target: str) -> None:
    docker = tmp_path / "docker"
    docker.write_text(
        """#!/usr/bin/env bash
set -eu
if [[ "$1" == pull ]]; then
  if [[ ! -f first ]]; then
    printf '%s' "$2" > first
    echo 'connection reset by peer' >&2
    exit 1
  fi
  [[ "$2" == "$(cat first)" ]]
  printf x >> restored
elif [[ "$1" == run && "$*" == *digest-smoke* ]]; then
  mkdir -p digest-smoke/data/geodata
  printf x > digest-smoke/data/geodata/cities500.txt
  printf x > digest-smoke/data/geodata/geodata-date.txt
fi
""",
        encoding="utf-8",
    )
    docker.chmod(0o755)
    result = run_step(
        tmp_path,
        workflow_step("_build-data", target),
        DOCKER_RETRY_BASE_DELAY_SECONDS="0",
        DIGEST="sha256:test",
    )
    assert result.returncode == 0 and (tmp_path / "restored").read_text() == "x", result.stderr


@pytest.mark.parametrize(
    ("case", "success", "calls"),
    [
        ("rate_limit", True, 3),
        ("unavailable", False, 3),
        ("unauthorized", False, 1),
        ("empty", False, 1),
        ("missing", False, 1),
        ("wrong_image", False, 1),
        ("no_os", False, 1),
        ("bad_finding", False, 1),
        ("data_high", False, 1),
        ("server_high", False, 1),
        ("inherited", True, 1),
        ("comm_error", False, 1),
    ],
)
def test_trivy_gate(tmp_path: Path, case: str, success: bool, calls: int) -> None:
    trivy = tmp_path / "trivy"
    trivy.write_text(
        r"""#!/usr/bin/env bash
set -eu
while [[ "$1" != --output ]]; do shift; done
out=$2
image=$3
if [[ "$out" == *.txt ]]; then touch "$out"; exit 0; fi
if [[ "$out" == trivy-server-base-vuln.json ]]; then
  printf x >> calls
  case "$CASE" in
    rate_limit) if [[ $(wc -c < calls) -lt 3 ]]; then echo TOOMANYREQUESTS >&2; exit 1; fi ;;
    unavailable) echo '503 Service Unavailable' >&2; exit 1 ;;
    unauthorized) echo 'unauthorized: digest sha256:c429f' >&2; exit 1 ;;
    empty) echo '{}' > "$out"; exit 0 ;;
    missing) exit 0 ;;
    wrong_image) image=another ;;
    no_os) echo '{"ArtifactType":"container_image","ArtifactName":"'"$image"'","Results":[]}' > "$out"; exit 0 ;;
  esac
fi
vulns='[]'
case "$CASE:$out" in
  bad_finding:trivy-server-base-*) vulns='[{}]' ;;
  data_high:trivy-data-*|server_high:trivy-server-vuln.*|inherited:trivy-server-*)
    vulns='[{"VulnerabilityID":"example","PkgName":"pkg","InstalledVersion":"1","FixedVersion":"2"}]' ;;
esac
printf '{"ArtifactType":"container_image","ArtifactName":"%s","Results":[{"Class":"os-pkgs","Vulnerabilities":%s}]}' \
    "$image" "$vulns" > "$out"
""",
        encoding="utf-8",
    )
    trivy.chmod(0o755)
    result = run_step(
        tmp_path,
        'comm() { if [[ "$CASE" == comm_error ]]; then return 2; fi; command comm "$@"; }\n'
        + workflow_step("_build-data", "扫描镜像漏洞与许可证"),
        CASE=case,
        DOCKER_RETRY_BASE_DELAY_SECONDS="0",
        IMMICH_VERSION="release",
        DATA_DIGEST="sha256:data",
        SERVER_DIGEST="sha256:server",
        BASE_DIGEST="sha256:base",
    )
    assert (result.returncode == 0, (tmp_path / "calls").stat().st_size) == (success, calls), result.stderr


@pytest.mark.parametrize(
    ("subject", "run_id", "expected"),
    [
        ("自动更新数据失败", "50045839118", ""),
        ("自动更新数据失败", "500458391180", "create"),
        ("自动更新停摆", "50045839118", ""),
        ("自动更新停摆", "50045839117", "comment"),
    ],
)
def test_monitor_alert(tmp_path: Path, subject: str, run_id: str, expected: str) -> None:
    url = f"https://github.com/webees/immich-cn/actions/runs/{run_id}"
    issue = {
        "title": f"{subject}（2026-12-17）",
        "number": 388,
        "author": {"login": "app/github-actions"},
        "body": f"- 运行记录：{url}\n" if subject.endswith("失败") else f"<!-- immich-cn:update:failed:{run_id} -->",
        "comments": [],
    }
    result = run_step(
        tmp_path,
        r"""gh() {
  case "$1 $2" in
    "issue list") printf '%s' "$ISSUES" ;;
    "issue create"|"issue comment") echo "$2" ;;
    "label create") : ;;
    *) return 2 ;;
  esac
}
"""
        + workflow_step("monitor-update", "创建或更新告警 issue"),
        ISSUES=json.dumps([issue]),
        STATE="failed",
        DETAIL="更新失败",
        CHECK_EXIT_CODE="1",
        RUN_ID="50045839118",
        RUN_URL="https://github.com/webees/immich-cn/actions/runs/50067869911",
        TARGET="update",
    )
    assert (result.returncode, result.stdout.strip()) == (0, expected), result.stderr


def test_recovery_only_closes_own_alerts(tmp_path: Path) -> None:
    result = run_step(
        tmp_path,
        r"""gh() {
  case "$1 $2" in
    "issue list") echo '[{"number":4,"title":"自动更新停摆（旧）"},{"number":5,"title":"清理监控检查失败（旧）"},
                         {"number":6,"title":"自动清理失败（旧）"},{"number":7,"title":"每周清理停摆（旧）"}]' ;;
    "issue close") echo "$3" ;;
    "issue comment") : ;;
    *) return 2 ;;
  esac
}
"""
        + workflow_step("monitor-update", "关闭历史告警 issue"),
        TARGET="cleanup",
        STATE="ok",
    )
    assert (result.returncode, sorted(result.stdout.split())) == (0, ["5", "7"]), result.stderr


def test_release_does_not_close_alert_during_upload(tmp_path: Path) -> None:
    result = run_step(
        tmp_path,
        "gh() { return 77; }\n" + workflow_step("monitor-update", "关闭历史告警 issue"),
        TARGET="release",
        STATE="pending",
    )
    assert result.returncode == 0, result.stderr


def test_weekly_cleanup_cannot_be_masked_by_manual_dry_run(monkeypatch: pytest.MonkeyPatch) -> None:
    def runs(self: GitHubClient, method: str, path: str) -> dict:
        now = datetime.now(UTC)
        return {
            "workflow_runs": [
                {
                    "id": i,
                    "event": event,
                    "created_at": (now - timedelta(days=days)).isoformat(),
                    "conclusion": "success" if event == "workflow_dispatch" else "failure",
                    "status": "completed",
                }
                for i, event, days in [(2, "workflow_dispatch", 0), (1, "schedule", 1)]
                if "event=schedule" not in path or event == "schedule"
            ]
        }

    monkeypatch.setattr(GitHubClient, "_request", runs)
    args = [
        "--repository",
        "webees/immich-cn",
        "--token",
        "fake",
        "--workflow",
        "cleanup.yml",
        "--max-age-hours",
        "192",
    ]
    assert check_update_freshness.main(args) == 1


@pytest.mark.parametrize(
    ("age", "status", "expected"), [(4, "in_progress", 1), (1, "queued", 1), (1, "in_progress", 0)]
)
def test_release_deferral_is_bounded(age: int, status: str, expected: int, monkeypatch: pytest.MonkeyPatch) -> None:
    from scripts import check_release_health
    from scripts.cleanup import RunRecord

    run = RunRecord(1, "update", status, datetime.now(UTC) - timedelta(hours=age), "abc")
    monkeypatch.setenv("GITHUB_TOKEN", "fake")
    monkeypatch.setenv("GITHUB_REPOSITORY", "webees/immich-cn")
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setattr(GitHubClient, "release_payloads", lambda _self: [])
    monkeypatch.setattr(GitHubClient, "list_workflow_runs", lambda _self, _file: [run])
    assert check_release_health.main() == expected


@pytest.mark.parametrize("case", ["missing", "duplicate", "corrupt", "replaced", "no_snapshot", "bad_revision", "ok"])
def test_online_release_check(case: str) -> None:
    from scripts.check_release_health import expected_assets, release_errors

    digest = "0" * 64
    names = sorted(expected_assets() - {CHECKSUMS_FILE})
    checksum = hashlib.sha256("".join(f"{digest}  {name}\n" for name in names).encode()).hexdigest()
    assets = [{"name": name, "digest": "sha256:" + digest, "state": "uploaded", "size": 1} for name in names]
    assets.append({"name": CHECKSUMS_FILE, "digest": "sha256:" + checksum, "state": "uploaded", "size": 1})
    rolling = {"tag_name": "auto-release", "assets": assets.copy(), "published_at": "2026-11-01T00:00:00Z"}
    snapshot = {"tag_name": "data-2026-12-26", "assets": assets, "published_at": "2026-12-26T00:00:00Z"}
    revision = dict(snapshot, tag_name="data-2026-12-26-sha-a0b1c2d", published_at="2026-12-26T02:00:00Z")
    releases = [snapshot, rolling, revision]
    if case == "missing":
        rolling["assets"] = assets[1:]
    elif case == "duplicate":
        rolling["assets"] = [*assets, assets[0]]
    elif case == "corrupt":
        rolling["assets"] = [*assets[:-1], dict(assets[-1], digest=None)]
    elif case == "replaced":
        rolling["assets"] = [dict(assets[0], digest="sha256:" + "1" * 64), *assets[1:]]
    elif case == "no_snapshot":
        releases = [rolling]
    elif case == "bad_revision":
        revision["assets"] = assets[:-1]
    else:
        snapshot["assets"] = []
        releases.append(dict(revision, draft=True, published_at="2026-12-27T00:00:00Z", assets=[]))
    assert bool(release_errors(releases)) == (case != "ok")


def test_monitor_has_independent_checks() -> None:
    spec = yaml.safe_load((ROOT / ".github/workflows/monitor-update.yml").read_text(encoding="utf-8"))
    job = spec["jobs"]["freshness"]
    assert job["strategy"]["fail-fast"] is False
    assert set(job["strategy"]["matrix"]["target"]) == {"update", "cleanup", "release"}
    script = next(step["run"] for step in job["steps"] if step.get("id") == "freshness")
    assert "--workflow cleanup.yml --max-age-hours 192" in script
    assert "python -m scripts.check_release_health" in script
