"""校验 canonical-only 发布制品、manifest、归档安全与校验和。"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import shutil
import sqlite3
import stat
import sys
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from immich_cn import artifact_spec
from immich_cn.artifact_spec import (
    CHECKSUMS_FILE,
    DATASET_FILE,
    DATASET_MEMBER,
    I18N_FILE,
    MANIFEST_FILE,
    PATTERNS_FILE,
    profile_id,
    scope_name,
    validate_artifact_id,
    validate_canonical_filename,
)
from immich_cn.display import validate_pattern
from immich_cn.errors import ConfigError
from immich_cn.localization import DEFAULT_STRIP_SUFFIXES, SPECIAL_ADMIN_TOP_LEVEL

GEO_COLUMNS = 19
MAX_ARCHIVE_UNCOMPRESSED_BYTES = 2 * 1024**3
MAX_ENTRY_UNCOMPRESSED_BYTES = 1024**3
MAX_COMPRESSION_RATIO = 200
ADMIN_LEVELS = ("admin1", "admin2", "admin3", "admin4")
GEONAME_FINGERPRINT_MASK = (1 << 128) - 1
GEONAME_FINGERPRINT_PERSON = b"immich-cn-places"
PLACE_FINGERPRINT_PERSON = b"immich-cn-place"
FULL_PLACE_FINGERPRINT_QUERY = """
    SELECT geoname_id, latitude, longitude, feature_class, feature_code, country_code,
           admin1_code, admin2_code, admin3_code, admin4_code, population
    FROM places
"""
DEFAULT_PLACE_FINGERPRINT_QUERY = f"{FULL_PLACE_FINGERPRINT_QUERY} WHERE in_default = 1"

#: 同一次校验里，每个制品会被 manifest.artifacts、manifest.assets 与 checksums 各引用一次。
#: 真实 dist（615 MB）因此被重复读取约 2.9 遍（合计 1.77 GB）。按
#: 「路径 + mtime + ctime + 大小」缓存摘要，文件在校验期间被改动时缓存自动失效，
#: 即使调用方把 mtime 恢复成原值也不能复用旧摘要。
_DIGEST_CACHE: dict[tuple[Path, int, int, int], str] = {}


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(character in "0123456789abcdef" for character in value)


def _check_admin_entries(manifest: dict[str, object], errors: list[str]) -> None:
    """顶层 adminEntries 与 stats.adminEntries 必须表达同一组四级计数。"""
    top = manifest.get("adminEntries")
    stats = manifest.get("stats")
    nested = stats.get("adminEntries") if isinstance(stats, dict) else None
    if not isinstance(top, dict):
        errors.append(f"{MANIFEST_FILE} 缺少对象类型的 adminEntries")
        return
    if set(top) != set(ADMIN_LEVELS):
        errors.append(f"{MANIFEST_FILE} 的 adminEntries 必须包含 admin1/admin2/admin3/admin4")
    if any(not isinstance(value, int) or isinstance(value, bool) or value < 0 for value in top.values()):
        errors.append(f"{MANIFEST_FILE} 的 adminEntries 计数必须是非负整数")
    if not isinstance(nested, dict):
        errors.append(f"{MANIFEST_FILE} 缺少对象类型的 stats.adminEntries")
    elif top != nested:
        errors.append(f"{MANIFEST_FILE} 的 adminEntries 与 stats.adminEntries 不一致")


def sha256_file(path: Path) -> str:
    stat_result = path.stat()
    key = (path, stat_result.st_mtime_ns, stat_result.st_ctime_ns, stat_result.st_size)
    cached = _DIGEST_CACHE.get(key)
    if cached is not None:
        return cached
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    value = digest.hexdigest()
    _DIGEST_CACHE[key] = value
    return value


def _check_dataset_metadata(
    dist: Path,
    manifest: dict[str, object],
    asset_files: set[str],
    errors: list[str],
) -> None:
    """manifest.dataset 必须与规范数据集文件和 assets 投影一致。"""
    dataset = manifest.get("dataset")
    if not isinstance(dataset, dict):
        errors.append(f"{MANIFEST_FILE} 缺少对象类型的 dataset")
        return
    if dataset.get("file") != DATASET_FILE:
        errors.append(f"{MANIFEST_FILE} 的 dataset.file 不是 {DATASET_FILE}")
    if DATASET_FILE not in asset_files:
        errors.append(f"{MANIFEST_FILE} 的 dataset 未出现在 assets：{DATASET_FILE}")
    if dataset.get("format") != "immich-cn.dataset/1":
        errors.append(f"{MANIFEST_FILE} 的 dataset.format 不是 immich-cn.dataset/1")
    schema_version = dataset.get("schemaVersion")
    if not isinstance(schema_version, int) or isinstance(schema_version, bool) or schema_version != 1:
        errors.append(f"{MANIFEST_FILE} 的 dataset.schemaVersion 不是整数 1")

    path = dist / DATASET_FILE
    if not path.is_file():
        errors.append(f"{MANIFEST_FILE} 的 dataset 文件不存在或不是普通文件：{DATASET_FILE}")
        return
    size_bytes = dataset.get("sizeBytes")
    if not isinstance(size_bytes, int) or isinstance(size_bytes, bool):
        errors.append(f"{MANIFEST_FILE} 的 dataset.sizeBytes 不是整数")
    elif path.stat().st_size != size_bytes:
        errors.append(f"{MANIFEST_FILE} 的 dataset.sizeBytes 与文件不一致")
    digest = dataset.get("sha256")
    if not _is_sha256(digest):
        errors.append(f"{MANIFEST_FILE} 的 dataset.sha256 不是 64 位十六进制摘要")
    elif sha256_file(path) != digest:
        errors.append(f"{MANIFEST_FILE} 的 dataset.sha256 与文件不一致")


def check_manifest(dist: Path, errors: list[str]) -> None:
    manifest_path = dist / MANIFEST_FILE
    if not manifest_path.exists():
        errors.append(f"缺少 {MANIFEST_FILE}")
        return
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        errors.append(f"{MANIFEST_FILE} 无法解析：{error}")
        return
    if manifest.get("artifactSpecVersion") != 4:
        errors.append(f"{MANIFEST_FILE} 的 artifactSpecVersion 不是 4")

    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, list) or not artifacts:
        errors.append(f"{MANIFEST_FILE} 没有 canonical artifacts")
        return
    artifact_ids: set[str] = set()
    artifact_files: set[str] = set()
    for artifact in artifacts:
        if not isinstance(artifact, dict):
            errors.append(f"{MANIFEST_FILE} 的 artifacts 含非对象条目")
            continue
        artifact_id = str(artifact.get("id", ""))
        canonical_file = str(artifact.get("canonicalFile", ""))
        profile = str(artifact.get("profile", ""))
        pattern = artifact.get("pattern")
        pattern_valid = False
        if not isinstance(pattern, str) or not pattern:
            errors.append(f"{MANIFEST_FILE} 的 artifact {artifact_id or canonical_file!r} 缺少字符串 pattern")
        else:
            try:
                validate_pattern(pattern)
            except ConfigError as error:
                errors.append(f"{MANIFEST_FILE} 的 artifact pattern 不合法：{error}")
            else:
                pattern_valid = True
                actual_profile = profile_id(pattern)
                if actual_profile != profile:
                    errors.append(
                        f"{MANIFEST_FILE} 的 artifact pattern {pattern!r} 与 profile 不一致："
                        f"{actual_profile!r} != {profile!r}"
                    )
        full = artifact.get("full")
        full_valid = isinstance(full, bool)
        if not full_valid:
            errors.append(f"{MANIFEST_FILE} 的 artifact {artifact_id or canonical_file!r} 的 full 不是布尔值")
        scope = artifact.get("scope")
        if not isinstance(scope, str) or scope not in {"default", "full"}:
            errors.append(f"{MANIFEST_FILE} 的 artifact {artifact_id or canonical_file!r} 的 scope 不是 default/full")
        elif full_valid and scope != scope_name(full):
            errors.append(f"{MANIFEST_FILE} 的 artifact scope 与 full 不一致：{scope!r} != {scope_name(full)!r}")
        schema_version = artifact.get("schemaVersion")
        schema_valid = isinstance(schema_version, int) and not isinstance(schema_version, bool) and schema_version > 0
        if not schema_valid:
            errors.append(f"{MANIFEST_FILE} 的 artifact {artifact_id or canonical_file!r} 的 schemaVersion 不是正整数")
        if pattern_valid and full_valid and schema_valid:
            expected_id = artifact_spec.artifact_id(pattern, full, schema_version=schema_version)
            if artifact_id != expected_id:
                errors.append(
                    f"{MANIFEST_FILE} 的 artifact ID 与 pattern/scope/schemaVersion 不一致："
                    f"{artifact_id!r} != {expected_id!r}"
                )
            expected_canonical = artifact_spec.canonical_filename(pattern, full, schema_version=schema_version)
            if canonical_file != expected_canonical:
                errors.append(
                    f"{MANIFEST_FILE} 的 canonicalFile 与 pattern/scope/schemaVersion 不一致："
                    f"{canonical_file!r} != {expected_canonical!r}"
                )
        if not validate_artifact_id(artifact_id):
            errors.append(f"{MANIFEST_FILE} 含非法 artifact ID：{artifact_id!r}")
        if not validate_canonical_filename(canonical_file):
            errors.append(f"{MANIFEST_FILE} 含非法 canonical 文件名：{canonical_file!r}")
        if "{" in profile or "}" in profile or "_" in profile:
            errors.append(f"{MANIFEST_FILE} 的 profile 不稳定：{profile!r}")
        if artifact_id in artifact_ids:
            errors.append(f"{MANIFEST_FILE} 的 artifact ID 重复：{artifact_id}")
        artifact_ids.add(artifact_id)
        name = str(artifact.get("file", ""))
        artifact_files.add(name)
        if name != canonical_file:
            errors.append(f"{MANIFEST_FILE} 的 file 与 canonicalFile 不一致：{name!r} != {canonical_file!r}")
        _check_file_entry(dist, artifact, errors)

    assets = manifest.get("assets")
    asset_files: set[str] = set()
    if not isinstance(assets, list) or not assets:
        errors.append(f"{MANIFEST_FILE} 没有 assets 清单")
    else:
        asset_names: set[str] = set()
        for asset in assets:
            if not isinstance(asset, dict):
                errors.append(f"{MANIFEST_FILE} 的 assets 含非对象条目")
                continue
            name = str(asset.get("file", ""))
            if name in asset_names:
                errors.append(f"{MANIFEST_FILE} 的 asset 重复：{name}")
            asset_names.add(name)
            asset_files.add(name)
            _check_file_entry(dist, asset, errors)
    missing_assets = sorted(artifact_files - asset_files)
    if missing_assets:
        errors.append(f"{MANIFEST_FILE} 的 artifacts 未出现在 assets：" + "、".join(missing_assets))

    if manifest.get("patternsTable") != PATTERNS_FILE:
        errors.append(f"{MANIFEST_FILE} 的 patternsTable 不是 {PATTERNS_FILE}")
    _check_dataset_metadata(dist, manifest, asset_files, errors)
    _check_admin_entries(manifest, errors)


def check_published_stats(dist: Path, errors: list[str]) -> None:
    """要求 manifest 与每个 geodata 变体声明的统计口径完全一致。"""
    manifest_path = dist / MANIFEST_FILE
    if not manifest_path.is_file():
        return
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        errors.append(f"{MANIFEST_FILE} 无法读取发布统计：{error}")
        return
    if not isinstance(manifest, dict):
        errors.append(f"{MANIFEST_FILE} 不是对象，无法校验发布统计")
        return
    expected = manifest.get("stats")
    if not isinstance(expected, dict):
        errors.append(f"{MANIFEST_FILE} 缺少对象类型的 stats")
        return
    expected_generated_at = manifest.get("generatedAt")
    generated_at_valid = isinstance(expected_generated_at, str) and bool(expected_generated_at)
    if not generated_at_valid:
        errors.append(f"{MANIFEST_FILE} 的 generatedAt 不是非空字符串")
    config = manifest.get("config")
    expected_min_population = config.get("minPopulation") if isinstance(config, dict) else None
    min_population_valid = isinstance(expected_min_population, int) and not isinstance(expected_min_population, bool)
    if not min_population_valid:
        errors.append(f"{MANIFEST_FILE} 的 config.minPopulation 不是整数")
    artifact_by_file: dict[str, dict[str, object]] = {}
    for artifact in manifest.get("artifacts", []):
        if not isinstance(artifact, dict):
            continue
        file_name = artifact.get("file")
        if isinstance(file_name, str):
            artifact_by_file[file_name] = artifact
    for asset in manifest.get("assets", []):
        if not isinstance(asset, dict) or asset.get("kind") != "geodata":
            continue
        name = asset.get("file")
        if not isinstance(name, str):
            continue
        try:
            with zipfile.ZipFile(dist / name) as archive:
                build_info = json.loads(archive.read("geodata/build-info.json"))
            actual = build_info["stats"]
        except (
            OSError,
            KeyError,
            TypeError,
            ValueError,
            zipfile.BadZipFile,
            UnicodeDecodeError,
            json.JSONDecodeError,
        ) as error:
            errors.append(f"{name} 无法读取 build-info.json 统计数据：{error}")
            continue
        if not isinstance(actual, dict):
            errors.append(f"{name} 的 build-info.json stats 不是对象")
            continue
        if actual != expected:
            differing = sorted(key for key in set(expected) | set(actual) if expected.get(key) != actual.get(key))
            detail = ", ".join(differing[:5]) if differing else "未知字段"
            errors.append(f"{name} 的 build-info.json stats 与 manifest 不一致：{detail}")
        variant = build_info.get("variant")
        expected_artifact = artifact_by_file.get(name)
        if not isinstance(variant, dict):
            errors.append(f"{name} 的 build-info.json 缺少对象类型的 variant")
        elif expected_artifact is None:
            errors.append(f"{name} 的 build-info.json pattern 无法与 manifest 对拍")
        else:
            expected_pattern = expected_artifact.get("pattern")
            if variant.get("pattern") != expected_pattern:
                errors.append(
                    f"{name} 的 build-info.json pattern 与 manifest 不一致："
                    f"{variant.get('pattern')!r} != {expected_pattern!r}"
                )
            expected_full = expected_artifact.get("full")
            actual_full = variant.get("full")
            if not isinstance(actual_full, bool) or actual_full != expected_full:
                errors.append(
                    f"{name} 的 build-info.json full 与 manifest 不一致：{actual_full!r} != {expected_full!r}"
                )
            actual_min_population = variant.get("minPopulation")
            if min_population_valid and (
                not isinstance(actual_min_population, int)
                or isinstance(actual_min_population, bool)
                or actual_min_population != expected_min_population
            ):
                errors.append(
                    f"{name} 的 build-info.json minPopulation 与 manifest 不一致："
                    f"{actual_min_population!r} != {expected_min_population!r}"
                )
        actual_generated_at = build_info.get("generatedAt")
        if generated_at_valid and actual_generated_at != expected_generated_at:
            errors.append(
                f"{name} 的 build-info.json generatedAt 与 manifest 不一致："
                f"{actual_generated_at!r} != {expected_generated_at!r}"
            )


def _check_file_entry(dist: Path, entry: dict[str, object], errors: list[str]) -> None:
    name = str(entry.get("file", ""))
    path = dist / name
    if not path.is_file():
        errors.append(f"manifest 列出但文件不存在或不是普通文件：{name}")
        return
    size_bytes = entry.get("sizeBytes")
    if not isinstance(size_bytes, int) or isinstance(size_bytes, bool):
        errors.append(f"{name} 的 sizeBytes 不是整数")
    elif path.stat().st_size != size_bytes:
        errors.append(f"{name} 大小与 manifest 不一致")
    digest = entry.get("sha256")
    if not _is_sha256(digest):
        errors.append(f"{name} 的 sha256 不是 64 位十六进制摘要")
    elif sha256_file(path) != digest:
        errors.append(f"{name} SHA256 与 manifest 不一致")


@dataclass(frozen=True, slots=True)
class PlaceFingerprint:
    count: int
    geoname_digest: int
    content_digest: int


def _fingerprint_token(payload: bytes, person: bytes) -> int:
    return int.from_bytes(
        hashlib.blake2b(payload, digest_size=16, person=person).digest(),
        "big",
    )


def _update_place_fingerprint(fingerprint: PlaceFingerprint, values: tuple[object, ...]) -> PlaceFingerprint:
    geoname_token = _fingerprint_token(str(values[0]).encode("ascii"), GEONAME_FINGERPRINT_PERSON)
    content_token = _fingerprint_token(
        json.dumps(values, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
        PLACE_FINGERPRINT_PERSON,
    )
    return PlaceFingerprint(
        fingerprint.count + 1,
        (fingerprint.geoname_digest + geoname_token) & GEONAME_FINGERPRINT_MASK,
        (fingerprint.content_digest + content_token) & GEONAME_FINGERPRINT_MASK,
    )


def _adapter_place_fingerprint_values(fields: list[bytes]) -> tuple[object, ...]:
    latitude = float(fields[4])
    longitude = float(fields[5])
    if not math.isfinite(latitude) or not math.isfinite(longitude):
        raise ValueError("坐标不是有限数值")
    text = [fields[index].decode("utf-8") for index in (6, 7, 8, 10, 11, 12, 13)]
    return (
        int(fields[0]),
        latitude.hex(),
        longitude.hex(),
        *text,
        int(fields[14]),
    )


def _dataset_place_fingerprint_values(
    row: tuple[int, float, float, str, str, str, str, str, str, str, int],
) -> tuple[object, ...]:
    geoname_id, latitude, longitude, feature_class, feature_code, country, *codes, population = row
    latitude_value = float(latitude)
    longitude_value = float(longitude)
    if not math.isfinite(latitude_value) or not math.isfinite(longitude_value):
        raise ValueError("坐标不是有限数值")
    return (
        int(geoname_id),
        latitude_value.hex(),
        longitude_value.hex(),
        str(feature_class),
        str(feature_code),
        str(country),
        *(str(code) for code in codes),
        int(population),
    )


def _dataset_place_fingerprints(dist: Path, errors: list[str]) -> tuple[PlaceFingerprint, PlaceFingerprint] | None:
    """读取规范数据集的 default/full 地点指纹口径。"""
    dataset = dist / DATASET_FILE
    if not dataset.is_file():
        return None
    try:
        with (
            zipfile.ZipFile(dataset) as archive,
            tempfile.TemporaryDirectory(prefix="immich-cn-counts-") as temporary,
        ):
            sqlite_path = Path(temporary) / DATASET_MEMBER
            with archive.open(DATASET_MEMBER) as source, sqlite_path.open("wb") as target:
                shutil.copyfileobj(source, target)
            connection = sqlite3.connect(f"file:{sqlite_path}?mode=ro", uri=True)
            try:
                full = PlaceFingerprint(0, 0, 0)
                for row in connection.execute(FULL_PLACE_FINGERPRINT_QUERY):
                    full = _update_place_fingerprint(full, _dataset_place_fingerprint_values(row))
                default = PlaceFingerprint(0, 0, 0)
                for row in connection.execute(DEFAULT_PLACE_FINGERPRINT_QUERY):
                    default = _update_place_fingerprint(default, _dataset_place_fingerprint_values(row))
            finally:
                connection.close()
    except (KeyError, OSError, TypeError, ValueError, sqlite3.Error, zipfile.BadZipFile) as error:
        errors.append(f"无法读取规范数据集的 default/full 地点指纹：{error}")
        return None
    return default, full


def check_zips(dist: Path, errors: list[str]) -> int:
    checked = 0
    paths = [*sorted(dist.glob("immich-cn-geodata-*.zip")), dist / I18N_FILE]
    place_fingerprints = _dataset_place_fingerprints(dist, errors)
    for path in paths:
        if not path.exists():
            continue
        try:
            archive = zipfile.ZipFile(path)
        except (zipfile.BadZipFile, OSError) as error:
            errors.append(f"{path.name} 无法作为 zip 读取：{error}")
            continue
        with archive:
            bad = archive.testzip()
            if bad is not None:
                errors.append(f"{path.name} 内 {bad} 校验失败")
            check_zip_members(path, archive, errors)
            check_zip_budget(path, archive, errors)
            if path.name == I18N_FILE:
                try:
                    license_text = archive.read("LICENSE").decode("utf-8")
                except (KeyError, UnicodeDecodeError):
                    errors.append(f"{path.name} 缺少可读的 LICENSE")
                else:
                    if "MIT License" not in license_text or "Copyright" not in license_text:
                        errors.append(f"{path.name} 的 LICENSE 不是完整的 MIT 版权声明")
                # 语言包必须被裁剪过：只保留 Immich 实际读取的 langs/en.json 与 LICENSE，
                # 否则整套语言目录会白白放大制品体积。
                members = set(archive.namelist())
                if "langs/en.json" not in members:
                    errors.append(f"{path.name} 缺少 langs/en.json")
                extra_langs = sorted(name for name in members if name.startswith("langs/") and name != "langs/en.json")
                if extra_langs:
                    errors.append(
                        f"{path.name} 含 {len(extra_langs)} 个非必需语言文件（如 {extra_langs[0]}），"
                        "应只保留 langs/en.json"
                    )
                checked += 1
                continue
            entry = "geodata/cities500.txt"
            if entry not in archive.namelist():
                errors.append(f"{path.name} 缺少 {entry}")
                continue
            notice = "geodata/NOTICE.txt"
            if notice not in archive.namelist():
                errors.append(f"{path.name} 缺少 {notice}")
            else:
                notice_text = archive.read(notice).decode("utf-8", errors="replace")
                if "GeoNames" not in notice_text or "CC BY 4.0" not in notice_text:
                    errors.append(f"{path.name} 的 {notice} 缺少 GeoNames CC BY 4.0 署名")
            row_count = 0
            invalid_line: int | None = None
            invalid_id_line: int | None = None
            invalid_content_line: int | None = None
            actual_fingerprint = PlaceFingerprint(0, 0, 0)
            with archive.open(entry) as handle:
                for line_number, raw_line in enumerate(handle, 1):
                    row_count += 1
                    fields = raw_line.rstrip(b"\r\n").split(b"\t")
                    if invalid_line is None and len(fields) < GEO_COLUMNS:
                        invalid_line = line_number
                        continue
                    try:
                        values = _adapter_place_fingerprint_values(fields[:GEO_COLUMNS])
                    except UnicodeDecodeError:
                        if invalid_content_line is None:
                            invalid_content_line = line_number
                        continue
                    except (IndexError, ValueError):
                        try:
                            int(fields[0])
                        except (IndexError, ValueError):
                            if invalid_id_line is None:
                                invalid_id_line = line_number
                        else:
                            if invalid_content_line is None:
                                invalid_content_line = line_number
                        continue
                    actual_fingerprint = _update_place_fingerprint(actual_fingerprint, values)
            if invalid_line is not None:
                errors.append(f"{path.name} 的 {entry} 第 {invalid_line} 行列数不足")
            if invalid_id_line is not None:
                errors.append(f"{path.name} 的 {entry} 第 {invalid_id_line} 行 geoname_id 不是整数")
            if invalid_content_line is not None:
                errors.append(f"{path.name} 的 {entry} 第 {invalid_content_line} 行稳定字段无法解析")
            if place_fingerprints is not None:
                if path.name.endswith("-default-v1.zip"):
                    scope, expected = "default", place_fingerprints[0]
                elif path.name.endswith("-full-v1.zip"):
                    scope, expected = "full", place_fingerprints[1]
                else:
                    scope = ""
                    expected = PlaceFingerprint(-1, 0, 0)
                if scope and row_count != expected.count:
                    errors.append(
                        f"{path.name} 的 {entry} 行数与规范数据集 {scope} 口径不一致：{row_count}/{expected.count}"
                    )
                elif scope and invalid_line is None and invalid_id_line is None and invalid_content_line is None:
                    if actual_fingerprint.geoname_digest != expected.geoname_digest:
                        errors.append(f"{path.name} 的 {entry} 的 geoname_id 指纹与规范数据集 {scope} 口径不一致")
                    elif actual_fingerprint.content_digest != expected.content_digest:
                        errors.append(f"{path.name} 的 {entry} 的内容指纹与规范数据集 {scope} 口径不一致")
            checked += 1
    return checked


def check_dataset(dist: Path, errors: list[str]) -> None:
    """校验 canonical 数据集归档、SQLite 结构和来源署名。"""
    path = dist / DATASET_FILE
    if not path.exists():
        errors.append(f"缺少约定制品：{DATASET_FILE}")
        return
    try:
        archive = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError) as error:
        errors.append(f"{path.name} 无法作为 zip 读取：{error}")
        return
    manifest_stats: dict[str, object] | None = None
    manifest_path = dist / MANIFEST_FILE
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(manifest, dict) and isinstance(manifest.get("stats"), dict):
                manifest_stats = manifest["stats"]
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            pass
    with archive:
        bad = archive.testzip()
        if bad is not None:
            errors.append(f"{path.name} 内 {bad} 校验失败")
        check_zip_members(path, archive, errors)
        check_zip_budget(path, archive, errors)
        required = {DATASET_MEMBER, "schema.json", "NOTICE.txt", "README.txt"}
        missing = sorted(required - set(archive.namelist()))
        if missing:
            errors.append(f"{path.name} 缺少成员：{', '.join(missing)}")
            return
        try:
            schema = json.loads(archive.read("schema.json").decode("utf-8"))
        except (KeyError, UnicodeDecodeError, json.JSONDecodeError) as error:
            errors.append(f"{path.name} 的 schema.json 无法解析：{error}")
            return
        if schema.get("format") != "immich-cn.dataset/1" or schema.get("schemaVersion") != 1:
            errors.append(f"{path.name} 的规范格式版本不是 immich-cn.dataset/1")
        notice = archive.read("NOTICE.txt").decode("utf-8", errors="replace")
        if "GeoNames" not in notice or "CC BY 4.0" not in notice:
            errors.append(f"{path.name} 的 NOTICE.txt 缺少 GeoNames CC BY 4.0 署名")

        with tempfile.TemporaryDirectory(prefix="immich-cn-dataset-") as temporary:
            sqlite_path = Path(temporary) / DATASET_MEMBER
            with archive.open(DATASET_MEMBER) as source, sqlite_path.open("wb") as target:
                shutil.copyfileobj(source, target)
            try:
                connection = sqlite3.connect(f"file:{sqlite_path}?mode=ro", uri=True)
            except sqlite3.Error as error:
                errors.append(f"{path.name} 的 {DATASET_MEMBER} 无法打开：{error}")
                return
            try:
                tables = {
                    row[0]
                    for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
                }
                required_tables = {
                    "dataset_meta",
                    "sources",
                    "countries",
                    "admin_areas",
                    "places",
                    "place_names",
                }
                if missing_tables := sorted(required_tables - tables):
                    errors.append(f"{path.name} 的 SQLite 缺少表：{', '.join(missing_tables)}")
                    return
                place_count = connection.execute("SELECT COUNT(*) FROM places").fetchone()[0]
                name_count = connection.execute("SELECT COUNT(*) FROM place_names").fetchone()[0]
                meta = dict(connection.execute("SELECT key, value FROM dataset_meta").fetchall())
                if place_count < 1:
                    errors.append(f"{path.name} 的 places 表为空")
                if name_count != place_count:
                    errors.append(f"{path.name} 的 places/place_names 数量不一致：{place_count}/{name_count}")
                missing_names, orphan_names = connection.execute(
                    """
                    SELECT
                        (SELECT COUNT(*) FROM places AS p
                         WHERE NOT EXISTS (
                             SELECT 1 FROM place_names AS n WHERE n.geoname_id = p.geoname_id
                         )),
                        (SELECT COUNT(*) FROM place_names AS n
                         WHERE NOT EXISTS (
                             SELECT 1 FROM places AS p WHERE p.geoname_id = n.geoname_id
                         ))
                    """
                ).fetchone()
                if missing_names or orphan_names:
                    errors.append(
                        f"{path.name} 的 place_names 未与 places 一一对应："
                        f"缺少 {missing_names} 条，孤儿 {orphan_names} 条"
                    )
                if meta.get("schemaVersion") != "1" or meta.get("format") != "immich-cn.dataset/1":
                    errors.append(f"{path.name} 的 dataset_meta 格式版本不一致")
                meta_place_count = meta.get("placeCount")
                if not isinstance(meta_place_count, str) or not meta_place_count.isdecimal():
                    errors.append(f"{path.name} 的 dataset_meta.placeCount 不是非负整数")
                elif int(meta_place_count) != place_count:
                    errors.append(
                        f"{path.name} 的 dataset_meta.placeCount 与 places 数量不一致：{meta_place_count}/{place_count}"
                    )
                if manifest_stats is not None:
                    published_places = manifest_stats.get("outputPlaces")
                    if not isinstance(published_places, int) or isinstance(published_places, bool):
                        errors.append(f"{path.name} 无法从 manifest.stats.outputPlaces 校验发布数量")
                    elif published_places != place_count:
                        errors.append(
                            f"{path.name} 的 manifest.stats.outputPlaces 与 places 数量不一致："
                            f"{published_places}/{place_count}"
                        )
                # 只查 places/place_names 不够：countries 为空会让 localized_places 的国家名全为 NULL。
                # 不查 sources——`--skip-fetch` 路径本来就不产生 SourceRecord，合成冒烟构建依赖它。
                counts = {
                    "countries": connection.execute("SELECT COUNT(*) FROM countries").fetchone()[0],
                    "admin_areas": connection.execute("SELECT COUNT(*) FROM admin_areas").fetchone()[0],
                }
                for label, count in counts.items():
                    if count < 1:
                        errors.append(f"{path.name} 的 {label} 表为空")
            except sqlite3.Error as error:
                errors.append(f"{path.name} 的 SQLite 结构无法校验：{error}")
            finally:
                connection.close()


def _dataset_admin_areas(dataset: Path) -> dict[tuple[int, str], str]:
    """读出规范数据集里 ``admin_areas`` 的 ``(level, code) -> name``。"""
    with zipfile.ZipFile(dataset) as archive, tempfile.TemporaryDirectory(prefix="immich-cn-admin-") as temporary:
        sqlite_path = Path(temporary) / DATASET_MEMBER
        with archive.open(DATASET_MEMBER) as source, sqlite_path.open("wb") as target:
            shutil.copyfileobj(source, target)
        connection = sqlite3.connect(f"file:{sqlite_path}?mode=ro", uri=True)
        try:
            return {
                (int(level), str(code)): str(name)
                for level, code, name in connection.execute("SELECT level, code, name FROM admin_areas")
            }
        finally:
            connection.close()


def _dataset_place_admin_names(dataset: Path) -> dict[tuple[int, str], set[str]]:
    """读出地点记录实际引用代码时使用的层级名称，供规范表反向校验。"""
    names: dict[tuple[int, str], set[str]] = {}
    with zipfile.ZipFile(dataset) as archive, tempfile.TemporaryDirectory(prefix="immich-cn-admin-") as temporary:
        sqlite_path = Path(temporary) / DATASET_MEMBER
        with archive.open(DATASET_MEMBER) as source, sqlite_path.open("wb") as target:
            shutil.copyfileobj(source, target)
        connection = sqlite3.connect(f"file:{sqlite_path}?mode=ro", uri=True)
        try:
            rows = connection.execute(
                """
                SELECT p.country_code, p.admin1_code, p.admin2_code, p.admin3_code,
                       p.admin4_code, n.admin1, n.admin2, n.admin3, n.admin4
                FROM places AS p JOIN place_names AS n USING (geoname_id)
                """
            )
            for country, a1, a2, a3, a4, n1, n2, n3, n4 in rows:
                for level, codes, name in (
                    (1, (a1,), n1),
                    (2, (a1, a2), n2),
                    (3, (a1, a2, a3), n3),
                    (4, (a1, a2, a3, a4), n4),
                ):
                    if all(codes) and name:
                        code = ".".join((country, *codes))
                        names.setdefault((level, code), set()).add(str(name))
        finally:
            connection.close()
    return names


def _adapter_admin_names(geodata: Path) -> dict[tuple[int, str], str]:
    """读出 Immich 适配器里 admin1/admin2 表的 ``(level, code) -> name``。"""
    names: dict[tuple[int, str], str] = {}
    with zipfile.ZipFile(geodata) as archive:
        for member, level in (("geodata/admin1CodesASCII.txt", 1), ("geodata/admin2Codes.txt", 2)):
            for line in archive.read(member).decode("utf-8").splitlines():
                fields = line.split("\t")
                if len(fields) >= 2 and fields[0]:
                    names[(level, fields[0])] = fields[1]
    return names


def check_admin_area_consistency(dist: Path, errors: list[str]) -> None:
    """规范数据集与全部 Immich 适配器变体必须给出同一份行政层级名称。

    两者由同一次构建产出，规范数据集是事实源。唯一的例外是 HK/MO 的 level-1：GeoNames
    把区/堂区当作 admin1，而 Immich 会把 admin1Name 当"省/州"展示，因此适配器按
    ``SPECIAL_ADMIN_TOP_LEVEL`` 刻意改写成特别行政区名称。除此之外的任何差异都说明
    两份制品已经不来自同一次构建，必须失败而不是任其漂移。
    """
    dataset = dist / DATASET_FILE
    candidates = sorted(dist.glob("immich-cn-geodata-*-v1.zip"))
    if not dataset.exists() or not candidates:
        return  # 缺件由 check_required_files / check_dataset 负责报错
    try:
        dataset_admin = _dataset_admin_areas(dataset)
        place_admin = _dataset_place_admin_names(dataset)
    except (zipfile.BadZipFile, OSError, sqlite3.Error, UnicodeDecodeError, KeyError) as error:
        errors.append(f"无法读取规范数据集的 admin 层级（{DATASET_FILE}）：{error}")
        return
    if not dataset_admin or not place_admin:
        errors.append("admin 层级一致性检查没有可比较的规范数据，护栏可能已失效")
        return

    invalid: list[str] = []
    for (level, code), name in sorted(dataset_admin.items()):
        observed = place_admin.get((level, code), set())
        suffixes = DEFAULT_STRIP_SUFFIXES.get(code.split(".")[0], ())
        if observed and not any(
            candidate == name
            or any(
                candidate.endswith(suffix) and candidate[: -len(suffix)] == name
                for suffix in suffixes
                if candidate != suffix
            )
            for candidate in observed
        ):
            invalid.append(f"{code}: name={name!r} places={sorted(observed)[:2]}")
    if invalid:
        errors.append(f"规范数据集 admin_areas 有 {len(invalid)} 个名称无法由地点记录推导：" + "；".join(invalid[:5]))

    for geodata in candidates:
        try:
            adapter_admin = _adapter_admin_names(geodata)
        except (zipfile.BadZipFile, OSError, UnicodeDecodeError, KeyError) as error:
            errors.append(f"无法比对 admin 层级一致性（{geodata.name} vs {DATASET_FILE}）：{error}")
            continue
        if not adapter_admin:
            errors.append(f"{geodata.name} 的 admin 层级一致性检查没有可比较的数据，护栏可能已失效")
            continue

        mismatches: list[str] = []
        for (level, code), adapter_name in sorted(adapter_admin.items()):
            dataset_name = dataset_admin.get((level, code))
            if dataset_name is None or dataset_name == adapter_name:
                continue
            country = code.split(".")[0]
            override = SPECIAL_ADMIN_TOP_LEVEL.get(country)
            if level == 1 and override is not None and adapter_name == override:
                continue
            mismatches.append(f"{code}: dataset={dataset_name!r} adapter={adapter_name!r}")
        if mismatches:
            errors.append(
                f"{geodata.name} 与规范数据集的 admin 名称有 {len(mismatches)} 处未记录差异："
                + "；".join(mismatches[:5])
                + "（只允许 HK/MO 的 level-1 显式覆盖）"
            )

        for country, expected in sorted(SPECIAL_ADMIN_TOP_LEVEL.items()):
            codes = [code for level, code in adapter_admin if level == 1 and code.startswith(f"{country}.")]
            if not codes:
                continue
            wrong = [code for code in codes if adapter_admin[(1, code)] != expected]
            if wrong:
                errors.append(
                    f"{geodata.name} 的 {country} admin1 特别行政区覆盖未生效：{wrong[:3]} 的名称不是 {expected!r}"
                )


def check_admin_code_resolution(dist: Path, errors: list[str]) -> None:
    """适配器自己的 cities500.txt 引用的行政代码必须能在同一份制品的 adminN 表里解析。

    Immich 用 ``${country}.${admin1}``（admin1Name）与 ``${country}.${admin1}.${admin2}``
    （admin2Name）做键；缺条目的行会写入 ``null``，按该行政区名检索就会落空。
    """
    candidates = sorted(dist.glob("immich-cn-geodata-*-v1.zip"))
    if not candidates:
        return  # 缺件由 check_required_files / check_zips 负责报错
    for geodata in candidates:
        unresolved1: dict[str, int] = {}
        unresolved2: dict[str, int] = {}
        try:
            names = _adapter_admin_names(geodata)
            with zipfile.ZipFile(geodata) as archive, archive.open("geodata/cities500.txt") as handle:
                for raw_line in handle:
                    fields = raw_line.decode("utf-8").rstrip("\n").split("\t")
                    if len(fields) < 19:
                        continue
                    country, admin1, admin2 = fields[8], fields[10], fields[11]
                    if admin1 and (1, f"{country}.{admin1}") not in names:
                        key = f"{country}.{admin1}"
                        unresolved1[key] = unresolved1.get(key, 0) + 1
                    if admin2 and (2, f"{country}.{admin1}.{admin2}") not in names:
                        key = f"{country}.{admin1}.{admin2}"
                        unresolved2[key] = unresolved2.get(key, 0) + 1
        except (zipfile.BadZipFile, OSError, UnicodeDecodeError, KeyError) as error:
            errors.append(f"无法校验行政代码可解析性（{geodata.name}）：{error}")
            continue
        if unresolved1 or unresolved2:
            samples = "、".join(sorted(unresolved1)[:3] + sorted(unresolved2)[:3])
            errors.append(
                f"{geodata.name} 有 {len(unresolved1) + len(unresolved2)} 个行政代码无法解析"
                f"（admin1 {sum(unresolved1.values())} 行、admin2 {sum(unresolved2.values())} 行）：{samples}"
            )


def check_zip_members(path: Path, archive: zipfile.ZipFile, errors: list[str]) -> None:
    """拒绝可能造成 Zip Slip 或符号链接逃逸的归档成员。"""
    seen: dict[str, int] = {}
    for info in archive.infolist():
        raw = info.filename.replace("\\", "/")
        seen[raw] = seen.get(raw, 0) + 1
        member = PurePosixPath(raw)
        if raw.startswith("/") or member.is_absolute() or ".." in member.parts:
            errors.append(f"{path.name} 的归档成员 {info.filename!r} 路径越界")
            continue
        if len(raw) >= 2 and raw[1] == ":" and raw[0].isalpha():
            errors.append(f"{path.name} 的归档成员 {info.filename!r} 使用绝对路径")
            continue
        if stat.S_ISLNK(info.external_attr >> 16):
            errors.append(f"{path.name} 的归档成员 {info.filename!r} 是符号链接")
    # 同名重复成员会让「已校验的内容」与「解压后生效的内容」不一致：
    # ZipFile.read 取最后一个，`unzip -p` 会把两个成员首尾拼接，解压则覆盖成最后一个。
    duplicates = sorted(name for name, count in seen.items() if count > 1)
    if duplicates:
        errors.append(f"{path.name} 含同名重复归档成员：" + "、".join(duplicates))


def check_zip_budget(path: Path, archive: zipfile.ZipFile, errors: list[str]) -> None:
    """限制单成员/整包解压总量与压缩比，避免制品成为 zip 炸弹。"""
    total = 0
    for info in archive.infolist():
        if info.is_dir():
            continue
        total += info.file_size
        if info.file_size > MAX_ENTRY_UNCOMPRESSED_BYTES:
            errors.append(f"{path.name} 的归档成员 {info.filename!r} 解压后超过 {MAX_ENTRY_UNCOMPRESSED_BYTES} 字节")
        ratio = info.file_size / max(info.compress_size, 1)
        if info.file_size and ratio > MAX_COMPRESSION_RATIO:
            errors.append(f"{path.name} 的归档成员 {info.filename!r} 压缩比 {ratio:.1f} 超过 {MAX_COMPRESSION_RATIO}")
    if total > MAX_ARCHIVE_UNCOMPRESSED_BYTES:
        errors.append(f"{path.name} 解压总量 {total} 超过 {MAX_ARCHIVE_UNCOMPRESSED_BYTES} 字节")


def check_checksums(dist: Path, errors: list[str]) -> int:
    path = dist / CHECKSUMS_FILE
    if not path.exists():
        errors.append(f"缺少 {CHECKSUMS_FILE}")
        return 0
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not lines:
        errors.append(f"{CHECKSUMS_FILE} 为空")
        return 0
    verified = 0
    names: list[str] = []
    for line in lines:
        digest, separator, name = line.partition("  ")
        if not separator or not name or not _is_sha256(digest) or "/" in name or "\\" in name or name in {".", ".."}:
            errors.append(f"{CHECKSUMS_FILE} 含格式错误的条目：{line!r}")
            continue
        names.append(name)
        target = dist / name
        if not target.is_file():
            errors.append(f"{CHECKSUMS_FILE} 列出的文件不存在：{name}")
            continue
        if sha256_file(target) != digest:
            errors.append(f"{CHECKSUMS_FILE} 与实际文件不符：{name}")
        verified += 1
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        errors.append(f"{CHECKSUMS_FILE} 含重复条目：" + "、".join(duplicates))

    manifest_path = dist / MANIFEST_FILE
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            manifest = None
        if isinstance(manifest, dict):
            expected = {MANIFEST_FILE}
            for entry in manifest.get("assets") or []:
                if isinstance(entry, dict) and isinstance(entry.get("file"), str):
                    expected.add(entry["file"])
            actual = set(names)
            missing = sorted(expected - actual)
            extra = sorted(actual - expected)
            if missing:
                errors.append(f"{CHECKSUMS_FILE} 未覆盖 manifest assets：" + "、".join(missing))
            if extra:
                errors.append(f"{CHECKSUMS_FILE} 含 manifest 未登记的条目：" + "、".join(extra))
    return verified


def check_dist_entries(dist: Path, errors: list[str]) -> None:
    """dist 只应包含本次构建登记的制品。

    发布路径是 `gh release upload ... dist/*` / `gh release create ... dist/*`，
    因此任何残留文件都会被一起上传；历史命名或临时文件不能被静默放过。
    """
    manifest_path = dist / MANIFEST_FILE
    if not manifest_path.is_file():
        return  # 缺少 manifest 已由 check_required_files 报出
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        errors.append(f"{MANIFEST_FILE} 不是合法 JSON：{error}")
        return
    if not isinstance(manifest, dict):
        errors.append(f"{MANIFEST_FILE} 顶层不是对象")
        return

    allowed = {MANIFEST_FILE, CHECKSUMS_FILE}
    for key in ("artifacts", "assets"):
        for entry in manifest.get(key) or []:
            if isinstance(entry, dict) and isinstance(entry.get("file"), str):
                allowed.add(entry["file"])
    unexpected = sorted(path.name for path in dist.iterdir() if path.name not in allowed)
    if unexpected:
        errors.append(
            "dist 含未登记的残留文件（发布会用 dist/* 一起上传）："
            + "、".join(unexpected)
            + "；请清理后重跑，或用 `immich-cn all --clean`"
        )


def check_required_files(dist: Path, errors: list[str]) -> None:
    required = (
        "immich-cn-geodata-admin2-default-v1.zip",
        "immich-cn-geodata-admin2-full-v1.zip",
        DATASET_FILE,
        PATTERNS_FILE,
        I18N_FILE,
        MANIFEST_FILE,
        CHECKSUMS_FILE,
    )
    for name in required:
        if not (dist / name).exists():
            errors.append(f"缺少约定制品：{name}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dist", nargs="?", type=Path, default=Path("dist"))
    args = parser.parse_args(argv)

    errors: list[str] = []
    check_required_files(args.dist, errors)
    check_manifest(args.dist, errors)
    check_published_stats(args.dist, errors)
    check_dist_entries(args.dist, errors)
    zips = check_zips(args.dist, errors)
    check_dataset(args.dist, errors)
    check_admin_area_consistency(args.dist, errors)
    check_admin_code_resolution(args.dist, errors)
    verified = check_checksums(args.dist, errors)

    for error in errors:
        print(f"[!!] {error}")
    if errors:
        print(f"制品校验失败：{len(errors)} 项")
        return 1
    print(f"制品校验通过：{zips} 个压缩包、{verified} 项校验和")
    return 0


if __name__ == "__main__":
    sys.exit(main())
