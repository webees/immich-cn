"""CLI 分派与错误边界必须返回稳定退出码，不能把失败场景吞成成功。"""

from __future__ import annotations

import runpy
from pathlib import Path
from types import SimpleNamespace

import pytest

import immich_cn.cli as cli
from immich_cn.errors import ConfigError, VerifyError


def test_python_module_entrypoint_exits_with_cli_status(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "main", lambda: 7)

    with pytest.raises(SystemExit) as captured:
        runpy.run_module("immich_cn", run_name="__main__", alter_sys=True)

    assert captured.value.code == 7


def test_cli_without_command_prints_help_and_fails(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main([]) == cli.EXIT_ERROR
    assert "usage: immich-cn" in capsys.readouterr().out


def test_cli_clean_then_fetch_removes_only_build_and_dist(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    build_dir = tmp_path / "build"
    dist_dir = tmp_path / "dist"
    cache_dir = tmp_path / "cache"
    build_dir.mkdir()
    dist_dir.mkdir()
    cache_dir.mkdir()
    captured: list[object] = []
    monkeypatch.setattr(cli, "fetch_sources", lambda options: captured.append(options))

    code = cli.main(
        [
            "--work-dir",
            str(build_dir),
            "--dist-dir",
            str(dist_dir),
            "--cache-dir",
            str(cache_dir),
            "--clean",
            "--quiet",
            "fetch",
        ]
    )

    assert code == cli.EXIT_OK
    assert captured
    assert not build_dir.exists()
    assert not dist_dir.exists()
    assert cache_dir.exists()


def test_cli_build_logs_result_and_succeeds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = SimpleNamespace(
        geodata_dir=tmp_path / "geodata",
        stats=SimpleNamespace(output_places=12),
    )
    monkeypatch.setattr(cli, "run_build", lambda _options: result)

    assert cli.main(["--quiet", "build"]) == cli.EXIT_OK


def test_cli_all_packages_and_verifies_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = SimpleNamespace(
        geodata_dir=tmp_path / "geodata",
        stats=SimpleNamespace(output_places=12),
    )
    checked: list[object] = []
    monkeypatch.setattr(cli, "run_build", lambda _options: result)
    monkeypatch.setattr(
        cli,
        "package_all",
        lambda _options, _build: SimpleNamespace(dist_dir=tmp_path / "dist"),
    )
    monkeypatch.setattr(cli, "verify_geodata", lambda _path, **_kwargs: [object()])
    monkeypatch.setattr(cli, "format_results", lambda _results: "校验结果")
    monkeypatch.setattr(cli, "assert_valid", lambda _results: checked.append(_results))

    assert cli.main(["--quiet", "all"]) == cli.EXIT_OK
    assert len(checked) == 1


def test_cli_verify_maps_validation_failure_to_verify_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "verify_geodata", lambda _path, **_kwargs: [object()])
    monkeypatch.setattr(cli, "format_results", lambda _results: "校验结果")

    def fail(_results: list[object]) -> None:
        raise VerifyError("校验失败")

    monkeypatch.setattr(cli, "assert_valid", fail)

    assert cli.main(["verify", str(tmp_path)]) == cli.EXIT_VERIFY


def test_cli_fingerprint_and_artifact_errors_return_error(
    tmp_path: Path,
) -> None:
    missing = tmp_path / "missing.json"

    assert cli.main(["fingerprint", str(missing)]) == cli.EXIT_ERROR
    assert cli.main(["artifact", "resolve", "--manifest", str(missing)]) == cli.EXIT_ERROR


def test_cli_pipeline_error_returns_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(_options: object) -> None:
        raise ConfigError("配置错误")

    monkeypatch.setattr(cli, "fetch_sources", fail)

    assert cli.main(["--quiet", "fetch"]) == cli.EXIT_ERROR
