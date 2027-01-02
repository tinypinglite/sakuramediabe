"""STRM 导出全局配置、边界校验与签名密钥轮换服务。"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlparse

from peewee import IntegrityError

from src.common.errors import ApiError
from src.common.media_paths import media_clip_root_path, media_image_root_path
from src.common.runtime_time import utc_now_for_db
from src.config.config import settings
from src.i18n import translate
from src.model import MediaLibrary, StrmExportSettings, get_database
from src.model.playback.strm_export import (
    STRM_EXPORT_NFO_NAMING_MOVIE,
    generate_strm_signing_secret,
    normalize_strm_export_nfo_naming,
)
from src.plugins.provider_protocol import MEDIA_PROVIDER_REGISTRY
from src.schema.playback.strm_export import (
    StrmExportSettingsResource,
    StrmExportSettingsUpdateRequest,
)
from src.service.system.activity import task_runs

STRM_EXPORT_SYNC_TASK_KEY = "strm_export_sync"

_MANAGED_LIBRARY_PATH_KEYS = ("media_root_path", "manual_import_root_path")


def paths_overlap(path_a: Path, path_b: Path) -> bool:
    """判断两个规范路径是否存在相等或父子包含关系。"""
    return (
        path_a == path_b
        or path_a.is_relative_to(path_b)
        or path_b.is_relative_to(path_a)
    )


def _is_local_filesystem_library(provider_key: str) -> bool:
    """仅本地文件系统库的 media_root_path / manual_import_root_path 是宿主机路径；云盘库为虚拟路径。"""
    return provider_key == "local" or MEDIA_PROVIDER_REGISTRY.supports_in_place_import(
        provider_key
    )


def _managed_root_paths() -> list[Path]:
    managed: list[Path] = [
        media_image_root_path().resolve(strict=False),
        media_clip_root_path().resolve(strict=False),
    ]
    for library in MediaLibrary.select(
        MediaLibrary.provider_key,
        MediaLibrary.library_mode,
        MediaLibrary.library_config,
    ):
        if not _is_local_filesystem_library(library.provider_key):
            continue
        config = library.library_config
        if not isinstance(config, dict):
            continue
        for key in _MANAGED_LIBRARY_PATH_KEYS:
            raw_path = config.get(key)
            if not isinstance(raw_path, str):
                continue
            stripped = raw_path.strip()
            if not stripped or "\x00" in stripped:
                continue
            candidate = Path(stripped)
            if candidate.is_absolute():
                managed.append(candidate.resolve(strict=False))
        # 外部扫描库的扫描根目录同样禁止与 STRM 导出目录重叠。
        scan_roots = config.get("scan_roots")
        if isinstance(scan_roots, list):
            for entry in scan_roots:
                if not isinstance(entry, dict):
                    continue
                root_ref = entry.get("root_ref")
                raw_path = (
                    root_ref.get("path")
                    if isinstance(root_ref, dict)
                    else entry.get("display_path")
                )
                if not isinstance(raw_path, str):
                    continue
                stripped = raw_path.strip()
                if not stripped or "\x00" in stripped:
                    continue
                candidate = Path(stripped)
                if candidate.is_absolute():
                    managed.append(candidate.resolve(strict=False))
    return managed


def validate_export_root_path(raw_value: str) -> str:
    """校验导出根目录绝对路径、防穿越且不与受管资产/媒体库目录重叠。"""
    stripped = (raw_value or "").strip()
    if not stripped:
        return ""
    if "\x00" in stripped:
        raise ApiError(
            422,
            "strm_export_invalid_root_path",
            translate("errors.strm_export_invalid_root_path"),
            {"export_root_path": raw_value},
        )
    raw_segments = stripped.replace("\\", "/").split("/")
    candidate = Path(stripped)
    if (
        not candidate.is_absolute()
        or ".." in raw_segments
        or ".." in candidate.parts
    ):
        raise ApiError(
            422,
            "strm_export_invalid_root_path",
            translate("errors.strm_export_invalid_root_path"),
            {"export_root_path": raw_value},
        )
    resolved = candidate.resolve(strict=False)
    if resolved == Path(resolved.anchor):
        raise ApiError(
            422,
            "strm_export_invalid_root_path",
            translate("errors.strm_export_invalid_root_path"),
            {"export_root_path": raw_value},
        )
    for managed in _managed_root_paths():
        if paths_overlap(resolved, managed):
            raise ApiError(
                422,
                "strm_export_root_overlaps_managed_path",
                translate("errors.strm_export_root_overlaps_managed_path"),
                {
                    "export_root_path": stripped,
                    "conflict_path": str(managed),
                },
            )
    return stripped.rstrip("/")


def validate_base_url(raw_value: str) -> str:
    """校验外部访问根 URL（仅允许无凭据、无 query/fragment 的 HTTP/HTTPS，去除尾部斜杠）。"""
    stripped = (raw_value or "").strip()
    if not stripped:
        return ""
    if any(char.isspace() for char in stripped):
        raise ApiError(
            422,
            "strm_export_invalid_base_url",
            translate("errors.strm_export_invalid_base_url"),
            {"base_url": raw_value},
        )
    normalized = stripped.rstrip("/")
    parsed = urlparse(normalized)
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ApiError(
            422,
            "strm_export_invalid_base_url",
            translate("errors.strm_export_invalid_base_url"),
            {"base_url": raw_value},
        ) from exc
    if (
        not normalized
        or parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query != ""
        or parsed.fragment != ""
        or parsed.params != ""
        or "?" in normalized
        or "#" in normalized
    ):
        raise ApiError(
            422,
            "strm_export_invalid_base_url",
            translate("errors.strm_export_invalid_base_url"),
            {"base_url": raw_value},
        )
    return normalized


def validate_library_ids(
    library_ids: list[int],
    *,
    ignore_missing_ids: set[int] | None = None,
) -> list[int]:
    """校验导出媒体库 ID 列表全部存在并保序去重（正整数与类型校验已在 Schema 边界完成）。"""
    normalized = list(dict.fromkeys(library_ids))
    ids_to_check = (
        [item for item in normalized if item not in ignore_missing_ids]
        if ignore_missing_ids
        else normalized
    )
    if ids_to_check:
        existing_ids = {
            row[0]
            for row in MediaLibrary.select(MediaLibrary.id)
            .where(MediaLibrary.id.in_(ids_to_check))
            .tuples()
        }
        missing = [library_id for library_id in ids_to_check if library_id not in existing_ids]
        if missing:
            raise ApiError(
                422,
                "strm_export_library_not_found",
                translate("errors.strm_export_library_not_found"),
                {"library_ids": missing},
            )
    return normalized


def validate_active_config(
    *,
    export_root_path: str,
    base_url: str,
) -> tuple[str, str]:
    """校验启用状态或同步执行前的 export_root_path 与 base_url 完整性及安全性。"""
    normalized_root = validate_export_root_path(export_root_path)
    if not normalized_root:
        raise ApiError(
            422,
            "strm_export_root_required",
            translate("errors.strm_export_root_required"),
        )
    normalized_url = validate_base_url(base_url)
    if not normalized_url:
        raise ApiError(
            422,
            "strm_export_base_url_required",
            translate("errors.strm_export_base_url_required"),
        )
    return normalized_root, normalized_url


def seed_default_strm_export_settings(database) -> bool:
    """配置表为空时补入 id=1 默认行；已有行永不覆盖。"""
    with database.atomic():
        if StrmExportSettings.select(StrmExportSettings.id).where(
            StrmExportSettings.id == 1
        ).exists():
            return False
        StrmExportSettings.create(
            id=1,
            enabled=False,
            export_root_path="",
            base_url="",
            library_ids=[],
            export_extrafanart=False,
            nfo_naming=STRM_EXPORT_NFO_NAMING_MOVIE,
            signing_secret=generate_strm_signing_secret(),
            secret_rotated_at=None,
        )
        return True


def _get_or_create_row(*, for_update: bool = False) -> StrmExportSettings:
    query = StrmExportSettings.select().where(StrmExportSettings.id == 1)
    if for_update:
        query = query.for_update()
    row = query.get_or_none()
    if row is not None:
        if not row.signing_secret:
            row.signing_secret = generate_strm_signing_secret()
            row.save(only=[StrmExportSettings.signing_secret])
        return row
    try:
        return StrmExportSettings.create(
            id=1,
            enabled=False,
            export_root_path="",
            base_url="",
            library_ids=[],
            export_extrafanart=False,
            nfo_naming=STRM_EXPORT_NFO_NAMING_MOVIE,
            signing_secret=generate_strm_signing_secret(),
            secret_rotated_at=None,
        )
    except IntegrityError:
        retry_query = StrmExportSettings.select().where(StrmExportSettings.id == 1)
        if for_update:
            retry_query = retry_query.for_update()
        row = retry_query.get_or_none()
        if row is None:
            raise
        if not row.signing_secret:
            row.signing_secret = generate_strm_signing_secret()
            row.save(only=[StrmExportSettings.signing_secret])
        return row


def get_row() -> StrmExportSettings:
    """返回单例配置模型（供只读代理与同步服务内部使用）。"""
    return _get_or_create_row()


def _to_resource(row: StrmExportSettings) -> StrmExportSettingsResource:
    latest_runs = task_runs.latest_task_runs_by_keys([STRM_EXPORT_SYNC_TASK_KEY])
    last_run = latest_runs.get(STRM_EXPORT_SYNC_TASK_KEY)
    return StrmExportSettingsResource(
        enabled=bool(row.enabled),
        export_root_path=row.export_root_path or "",
        base_url=row.base_url or "",
        library_ids=[int(item) for item in (row.library_ids or [])],
        export_extrafanart=bool(row.export_extrafanart),
        nfo_naming=normalize_strm_export_nfo_naming(row.nfo_naming),
        secret_rotated_at=row.secret_rotated_at,
        cron_expr=settings.scheduler.strm_export_sync_cron,
        last_task_run=(
            task_runs.to_task_run_resource(last_run)
            if last_run is not None
            else None
        ),
    )


def get_resource() -> StrmExportSettingsResource:
    return _to_resource(_get_or_create_row())


def update(payload: StrmExportSettingsUpdateRequest) -> StrmExportSettingsResource:
    patch = payload.model_dump(exclude_unset=True)
    with get_database().atomic():
        row = _get_or_create_row(for_update=True)
        existing_root = row.export_root_path or ""
        existing_base_url = row.base_url or ""
        existing_library_ids = [int(item) for item in (row.library_ids or [])]

        merged_enabled = bool(patch.get("enabled", row.enabled))
        merged_root_raw = patch.get("export_root_path", existing_root)
        merged_base_url_raw = patch.get("base_url", existing_base_url)
        merged_library_ids_raw = patch.get("library_ids", existing_library_ids)
        merged_extrafanart = bool(
            patch.get("export_extrafanart", row.export_extrafanart)
        )
        merged_nfo_naming = normalize_strm_export_nfo_naming(
            patch.get("nfo_naming", row.nfo_naming)
        )

        if merged_enabled:
            validated_root, validated_base_url = validate_active_config(
                export_root_path=merged_root_raw,
                base_url=merged_base_url_raw,
            )
            # 未显式改 library_ids 时保留旧配置，避免已被删除的旧库 ID 阻塞改 base_url 等其他字段。
            validated_library_ids = (
                validate_library_ids(merged_library_ids_raw)
                if "library_ids" in patch
                else existing_library_ids
            )
        else:
            # 停用场景下允许保留未改动的旧路径/旧库，避免后续新增本地库或删库造成无法关闭功能死锁。
            validated_root = (
                existing_root
                if merged_root_raw == existing_root
                else validate_export_root_path(merged_root_raw)
            )
            validated_base_url = (
                existing_base_url
                if merged_base_url_raw == existing_base_url
                else validate_base_url(merged_base_url_raw)
            )
            validated_library_ids = validate_library_ids(
                merged_library_ids_raw,
                ignore_missing_ids=set(existing_library_ids),
            )

        row.enabled = merged_enabled
        row.export_root_path = validated_root
        row.base_url = validated_base_url
        row.library_ids = validated_library_ids
        row.export_extrafanart = merged_extrafanart
        row.nfo_naming = merged_nfo_naming
        row.save(
            only=[
                StrmExportSettings.enabled,
                StrmExportSettings.export_root_path,
                StrmExportSettings.base_url,
                StrmExportSettings.library_ids,
                StrmExportSettings.export_extrafanart,
                StrmExportSettings.nfo_naming,
            ]
        )
    return _to_resource(row)


def reset_secret() -> StrmExportSettingsResource:
    with get_database().atomic():
        row = _get_or_create_row(for_update=True)
        row.signing_secret = generate_strm_signing_secret()
        row.secret_rotated_at = utc_now_for_db()
        row.save(
            only=[
                StrmExportSettings.signing_secret,
                StrmExportSettings.secret_rotated_at,
            ]
        )
    return _to_resource(row)


__all__ = [
    "STRM_EXPORT_SYNC_TASK_KEY",
    "get_resource",
    "get_row",
    "paths_overlap",
    "reset_secret",
    "seed_default_strm_export_settings",
    "update",
    "validate_active_config",
    "validate_base_url",
    "validate_export_root_path",
    "validate_library_ids",
]
