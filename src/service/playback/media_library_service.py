"""媒体库 CRUD（托管式 / 外部扫描式）、配置校验、扫描设置归一化与摘要统计。"""

from __future__ import annotations

from dataclasses import asdict
from typing import Any
from uuid import uuid4

from loguru import logger
from peewee import JOIN, Case, fn

from src.common.errors import ApiError
from src.model import (
    LIBRARY_CONTENT_KIND_JAV,
    LIBRARY_CONTENT_KIND_VIDEO,
    LIBRARY_MODE_EXTERNAL_SCAN,
    LIBRARY_MODE_MANAGED,
    LIBRARY_VIEW_MODE_AUTO,
    VALID_LIBRARY_CONTENT_KINDS,
    VALID_LIBRARY_MODES,
    VALID_LIBRARY_VIEW_MODES,
    BackgroundTaskRun,
    DownloadClient,
    Image,
    Media,
    MediaLibrary,
    Movie,
    StorageConnection,
    VideoItem,
    get_database,
)
from src.plugins.i18n import localize_config_field, localize_provider_bundle
from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_REGISTRY,
    PreparedLibraryConfig,
    ProviderOperationError,
    ProviderUnavailableError,
    ScanRootSpec,
    StorageSpaceUsage,
    is_v21_connection_bundle,
    supports_external_scan_bundle,
    supports_external_scan_sidecars_bundle,
    supports_external_scan_storage,
)
from src.schema.catalog.actors import ImageResource
from src.schema.playback.media_libraries import (
    MediaLibraryCreateRequest,
    MediaLibraryResource,
    MediaLibraryUpdateRequest,
)
from src.service.helpers import ensure_unique_name
from src.service.playback import (
    media_library_login_service,
    storage_connection_service,
)
from src.service.playback.operation_locks import (
    LIBRARY_LOCK,
    media_operation_lock,
)
from src.service.playback.provider_helpers import (
    connection_handle_for,
    library_handle_for,
    mask_secret_provider_config,
    merge_preserved_provider_config,
    provider_error,
    require_connection,
    require_library,
    require_media_provider,
    validate_provider_config,
)

EXTERNAL_LIBRARY_SCAN_TASK_KEY = "external_library_scan"
DEFAULT_EXCLUDE_PATTERNS: tuple[str, ...] = (
    "*.sample.*",
    "*trailer*",
    "@eaDir/*",
    "#recycle/*",
)
MIN_SCAN_INTERVAL_MINUTES = 5
MAX_SCAN_INTERVAL_MINUTES = 60 * 24 * 30
MAX_SCAN_ROOTS_PER_LIBRARY = 20

# 保留常量与缓存引用兼容既有测试。
SPACE_USAGE_CACHE_TTL_SECONDS = storage_connection_service.SPACE_USAGE_CACHE_TTL_SECONDS
_SPACE_USAGE_CACHE = storage_connection_service._SPACE_USAGE_CACHE


def _validate_name(name: str) -> str:
    normalized = (name or "").strip()
    if not normalized:
        raise ApiError(
            422, "invalid_media_library_name", "Media library name cannot be empty"
        )
    return normalized


def _ensure_name_available(
    name: str, exclude_library_id: int | None = None
) -> None:
    ensure_unique_name(
        MediaLibrary,
        name,
        exclude_id=exclude_library_id,
        error_code="media_library_name_conflict",
        error_message="Media library name already exists",
    )


def supports_external_scan_sidecars(provider_key: str) -> bool:
    """检查存储提供方是否允许外部扫描读取侧车文件（NFO / 侧车图片 / 外挂字幕）。"""
    try:
        bundle = MEDIA_PROVIDER_REGISTRY.require(provider_key)
    except ProviderUnavailableError:
        return provider_key == "local"
    return supports_external_scan_sidecars_bundle(bundle)


def default_scan_settings(
    *, provider_key: str, content_kind: str
) -> dict[str, Any]:
    is_local = provider_key == "local"
    allow_sidecars = supports_external_scan_sidecars(provider_key)
    settings: dict[str, Any] = {
        "auto_scan_enabled": True,
        "scan_interval_minutes": 30 if is_local else 1440,
        "min_video_size_bytes": None,
        "exclude_patterns": list(DEFAULT_EXCLUDE_PATTERNS),
        "local_write_settle_seconds": 30 if is_local else 0,
    }
    if content_kind == LIBRARY_CONTENT_KIND_JAV:
        settings.update(
            {
                "prefer_local_nfo": allow_sidecars,
                "fallback_online_scrape": True,
                "lock_nfo_metadata": allow_sidecars,
                "import_sidecar_extrafanart": False,
                "import_sidecar_subtitles": allow_sidecars,
            }
        )
    return settings


def normalize_scan_settings(
    *,
    provider_key: str,
    content_kind: str,
    submitted: dict[str, Any] | None,
    previous: dict[str, Any] | None = None,
) -> dict[str, Any]:
    merged = default_scan_settings(
        provider_key=provider_key, content_kind=content_kind
    )
    if isinstance(previous, dict):
        merged.update({k: v for k, v in previous.items() if k in merged})
    if submitted is not None:
        if not isinstance(submitted, dict):
            raise ApiError(
                422, "invalid_scan_settings", "scan_settings must be an object"
            )
        unknown = sorted(set(submitted) - set(merged))
        if unknown:
            raise ApiError(
                422,
                "invalid_scan_settings",
                "scan_settings contains unknown fields",
                {"fields": unknown},
            )
        merged.update(submitted)

    if not isinstance(merged["auto_scan_enabled"], bool):
        raise ApiError(422, "invalid_scan_settings", "auto_scan_enabled must be bool")
    interval = merged["scan_interval_minutes"]
    if (
        isinstance(interval, bool)
        or not isinstance(interval, int)
        or not (MIN_SCAN_INTERVAL_MINUTES <= interval <= MAX_SCAN_INTERVAL_MINUTES)
    ):
        raise ApiError(
            422,
            "invalid_scan_settings",
            f"scan_interval_minutes must be between {MIN_SCAN_INTERVAL_MINUTES} and {MAX_SCAN_INTERVAL_MINUTES}",
        )
    min_size = merged["min_video_size_bytes"]
    if min_size is not None and (
        isinstance(min_size, bool) or not isinstance(min_size, int) or min_size < 0
    ):
        raise ApiError(
            422, "invalid_scan_settings", "min_video_size_bytes must be >= 0 or null"
        )
    settle = merged["local_write_settle_seconds"]
    if isinstance(settle, bool) or not isinstance(settle, int) or not (0 <= settle <= 600):
        raise ApiError(
            422,
            "invalid_scan_settings",
            "local_write_settle_seconds must be between 0 and 600",
        )
    patterns = merged["exclude_patterns"]
    if not isinstance(patterns, list) or any(
        not isinstance(p, str) or not p.strip() for p in patterns
    ):
        raise ApiError(
            422,
            "invalid_scan_settings",
            "exclude_patterns must be a list of non-empty strings",
        )
    merged["exclude_patterns"] = [p.strip() for p in patterns]

    if content_kind == LIBRARY_CONTENT_KIND_JAV:
        for flag in (
            "prefer_local_nfo",
            "fallback_online_scrape",
            "lock_nfo_metadata",
            "import_sidecar_extrafanart",
            "import_sidecar_subtitles",
        ):
            if not isinstance(merged[flag], bool):
                raise ApiError(422, "invalid_scan_settings", f"{flag} must be bool")
        if not supports_external_scan_sidecars(provider_key):
            # 网盘等不支持侧车的存储一律归零，兼容存量库旧配置不报错。
            merged["prefer_local_nfo"] = False
            merged["lock_nfo_metadata"] = False
            merged["import_sidecar_extrafanart"] = False
            merged["import_sidecar_subtitles"] = False
    return merged


def parse_scan_roots(raw_roots: object) -> tuple[ScanRootSpec, ...]:
    if not isinstance(raw_roots, list) or not raw_roots:
        raise ApiError(
            422,
            "invalid_media_library_scan_roots",
            "外部扫描媒体库至少需要配置一个扫描目录",
        )
    if len(raw_roots) > MAX_SCAN_ROOTS_PER_LIBRARY:
        raise ApiError(
            422,
            "invalid_media_library_scan_roots",
            f"单个媒体库最多支持 {MAX_SCAN_ROOTS_PER_LIBRARY} 个扫描目录",
        )
    specs: list[ScanRootSpec] = []
    seen_keys: set[str] = set()
    for item in raw_roots:
        if not isinstance(item, dict):
            raise ApiError(
                422, "invalid_media_library_scan_roots", "扫描目录条目格式无效"
            )
        root_ref = item.get("root_ref")
        if not isinstance(root_ref, dict) or not root_ref:
            raise ApiError(
                422, "invalid_media_library_scan_roots", "扫描目录缺少有效 root_ref"
            )
        display_path = str(item.get("display_path") or "").strip()
        raw_key = str(item.get("root_key") or "").strip()
        root_key = raw_key or uuid4().hex[:12]
        if root_key in seen_keys:
            raise ApiError(
                422, "invalid_media_library_scan_roots", "扫描目录 root_key 重复"
            )
        seen_keys.add(root_key)
        specs.append(
            ScanRootSpec(
                root_key=root_key,
                root_ref=dict(root_ref),
                display_path=display_path or root_key,
            )
        )
    return tuple(specs)


def _serialize_scan_roots(specs: tuple[ScanRootSpec, ...]) -> list[dict[str, Any]]:
    return [
        {
            "root_key": spec.root_key,
            "root_ref": dict(spec.root_ref),
            "display_path": spec.display_path,
        }
        for spec in specs
    ]


def _active_scan_runs_by_library() -> dict[int, int]:
    runs = (
        BackgroundTaskRun.select(BackgroundTaskRun.id, BackgroundTaskRun.params)
        .where(
            BackgroundTaskRun.task_key == EXTERNAL_LIBRARY_SCAN_TASK_KEY,
            BackgroundTaskRun.state.in_(("pending", "running")),
        )
        .order_by(BackgroundTaskRun.id.desc())
    )
    active: dict[int, int] = {}
    for run in runs:
        params = run.params
        if not isinstance(params, dict):
            continue
        raw_lib_id = params.get("library_id")
        if isinstance(raw_lib_id, int) and raw_lib_id not in active:
            active[raw_lib_id] = run.id
    return active


def _library_stats(
    libraries: list[MediaLibrary],
) -> tuple[dict[int, dict[str, int]], dict[int, list[ImageResource]]]:
    library_ids = [lib.id for lib in libraries]
    if not library_ids:
        return {}, {}

    # 兼容 Migration B 之前与之后：通过 hasattr 判断 match_status 字段是否存在。
    has_match_status = hasattr(Media, "match_status")
    valid_expr = fn.SUM(Case(None, [(Media.valid == True, 1)], 0))
    invalid_expr = fn.SUM(Case(None, [(Media.valid == False, 1)], 0))
    if has_match_status:
        unmatched_expr = fn.SUM(
            Case(None, [(Media.match_status == "unmatched", 1)], 0)
        )
        rows = (
            Media.select(
                Media.library,
                fn.COUNT(Media.id),
                valid_expr,
                invalid_expr,
                unmatched_expr,
                fn.COUNT(fn.DISTINCT(Media.movie)),
                fn.COUNT(fn.DISTINCT(Media.video_item)),
            )
            .where(Media.library.in_(library_ids))
            .group_by(Media.library)
            .tuples()
        )
    else:
        rows = (
            Media.select(
                Media.library,
                fn.COUNT(Media.id),
                valid_expr,
                invalid_expr,
                fn.COUNT(fn.DISTINCT(Media.movie)),
                fn.COUNT(fn.DISTINCT(Media.video_item)),
            )
            .where(Media.library.in_(library_ids))
            .group_by(Media.library)
            .tuples()
        )

    stats: dict[int, dict[str, int]] = {}
    for row in rows:
        if has_match_status:
            lib_id, _total, valid_cnt, invalid_cnt, unmatched_cnt, movie_cnt, video_cnt = row
        else:
            lib_id, _total, valid_cnt, invalid_cnt, movie_cnt, video_cnt = row
            unmatched_cnt = 0
        stats[int(lib_id)] = {
            "valid_media_count": int(valid_cnt or 0),
            "invalid_media_count": int(invalid_cnt or 0),
            "unmatched_count": int(unmatched_cnt or 0),
            "item_count": int(movie_cnt or 0) + int(video_cnt or 0),
        }

    # 代表封面（最多 4 张）：按库分别取最近有封面的 Movie 或 VideoItem。
    covers_by_lib: dict[int, list[ImageResource]] = {lib_id: [] for lib_id in library_ids}
    movie_cover = Image.alias()
    video_cover = Image.alias()
    for lib in libraries:
        cover_rows = (
            Media.select(Media, Movie, movie_cover, VideoItem, video_cover)
            .join(Movie, JOIN.LEFT_OUTER, on=(Media.movie == Movie.movie_number))
            .join(
                movie_cover,
                JOIN.LEFT_OUTER,
                on=(Movie.cover_image == movie_cover.id),
                attr="cover_image",
            )
            .switch(Media)
            .join(VideoItem, JOIN.LEFT_OUTER)
            .join(
                video_cover,
                JOIN.LEFT_OUTER,
                on=(VideoItem.cover_image == video_cover.id),
                attr="cover_image",
            )
            .where(
                Media.library == lib.id,
                Media.valid == True,
                (Movie.cover_image.is_null(False) | VideoItem.cover_image.is_null(False)),
            )
            .order_by(Media.created_at.desc(), Media.id.desc())
            .limit(12)
        )
        seen_origins: set[str] = set()
        picked: list[ImageResource] = []
        for row in cover_rows:
            img = None
            if row.movie_number and row.movie.cover_image_id is not None:
                img = row.movie.cover_image
            elif row.video_item_id and row.video_item.cover_image_id is not None:
                img = row.video_item.cover_image
            if img is None or not img.origin or img.origin in seen_origins:
                continue
            seen_origins.add(img.origin)
            picked.append(ImageResource.from_attributes_model(img))
            if len(picked) >= 4:
                break
        covers_by_lib[lib.id] = picked
    return stats, covers_by_lib


def _to_library_resource(
    library: MediaLibrary,
    *,
    active_scans: dict[int, int] | None = None,
    stats: dict[str, int] | None = None,
    preview_covers: list[ImageResource] | None = None,
) -> MediaLibraryResource:
    resource = MediaLibraryResource.from_model(library)
    resource.supports_in_place_import = (
        library.library_mode == LIBRARY_MODE_MANAGED
        and MEDIA_PROVIDER_REGISTRY.supports_in_place_import(library.provider_key)
    )
    if active_scans is not None and library.id in active_scans:
        resource.is_scanning = True
        resource.active_scan_task_run_id = active_scans[library.id]
    if stats is not None:
        resource.item_count = stats["item_count"]
        resource.valid_media_count = stats["valid_media_count"]
        resource.invalid_media_count = stats["invalid_media_count"]
        resource.unmatched_count = stats["unmatched_count"]
    if preview_covers is not None:
        resource.preview_covers = preview_covers

    try:
        bundle = MEDIA_PROVIDER_REGISTRY.require(library.provider_key)
    except ProviderUnavailableError:
        resource.library_config = {}
        resource.provider_config = {}
        return resource

    if library.library_mode == LIBRARY_MODE_EXTERNAL_SCAN:
        extra_fields = tuple(getattr(bundle, "external_scan_config_fields", ()))
        masked_lib = mask_secret_provider_config(library.library_config, extra_fields)
        resource.library_config = masked_lib
        resource.provider_config = masked_lib
    elif is_v21_connection_bundle(bundle):
        conn_fields = tuple(bundle.connection_config_fields)
        lib_fields = tuple(getattr(bundle, "managed_library_config_fields", ()))
        masked_lib = mask_secret_provider_config(library.library_config, lib_fields)
        masked_conn = mask_secret_provider_config(
            library.connection.connection_config, conn_fields
        )
        resource.library_config = masked_lib
        resource.provider_config = {**masked_conn, **masked_lib}
    else:
        fields = tuple(getattr(bundle, "library_config_fields", ()))
        masked = mask_secret_provider_config(library.effective_provider_config, fields)
        resource.library_config = masked
        resource.provider_config = masked
    return resource


def _prepare_managed_library_config(
    *,
    bundle,
    connection: StorageConnection,
    submitted_config: dict[str, Any],
    previous_library: MediaLibrary | None,
) -> dict[str, Any]:
    fields = (
        tuple(getattr(bundle, "managed_library_config_fields", ()))
        if is_v21_connection_bundle(bundle)
        else tuple(getattr(bundle, "library_config_fields", ()))
    )
    validated = validate_provider_config(
        submitted_config,
        fields,
        error_code="invalid_media_library_provider_config",
    )
    merged = merge_preserved_provider_config(
        validated,
        previous_library.library_config if previous_library is not None else None,
        fields,
    )
    previous_handle = (
        library_handle_for(previous_library) if previous_library is not None else None
    )
    try:
        if is_v21_connection_bundle(bundle):
            prepared = bundle.prepare_library(
                connection=connection_handle_for(connection),
                library_mode=LIBRARY_MODE_MANAGED,
                submitted_config=merged,
                previous=previous_handle,
            )
            if not isinstance(prepared, PreparedLibraryConfig) or not isinstance(
                prepared.library_config, dict
            ):
                raise ApiError(
                    502, "provider_invalid_response", "媒体提供方返回了无效库配置"
                )
            return dict(prepared.library_config)
        prepared_legacy = bundle.prepare_library(
            submitted_config=merged,
            previous=previous_handle,
        )
    except ProviderOperationError as exc:
        raise provider_error(exc, include_details=False) from exc
    if not isinstance(prepared_legacy.provider_config, dict):
        raise ApiError(502, "provider_invalid_response", "媒体提供方返回了无效配置")
    return dict(prepared_legacy.provider_config)


def _prepare_scan_library_config(
    *,
    bundle,
    connection: StorageConnection,
    submitted_config: dict[str, Any],
    previous_library: MediaLibrary | None,
) -> dict[str, Any]:
    if not supports_external_scan_bundle(bundle):
        raise ApiError(
            422,
            "external_scan_unsupported",
            "该存储提供方不支持外部扫描媒体库",
            {"provider_key": connection.provider_key},
        )
    if not isinstance(submitted_config, dict):
        raise ApiError(
            422,
            "invalid_media_library_provider_config",
            "library_config must be an object",
        )
    raw_scan_roots = submitted_config.get("scan_roots")
    if raw_scan_roots is None and previous_library is not None:
        raw_scan_roots = (previous_library.library_config or {}).get("scan_roots")
    parsed_roots = parse_scan_roots(raw_scan_roots)

    extra_fields = tuple(getattr(bundle, "external_scan_config_fields", ()))
    extra_submitted = {
        k: v for k, v in submitted_config.items() if k != "scan_roots"
    }
    validated_extra = validate_provider_config(
        extra_submitted,
        extra_fields,
        error_code="invalid_media_library_provider_config",
    )
    previous_extra = (
        {
            k: v
            for k, v in (previous_library.library_config or {}).items()
            if k != "scan_roots"
        }
        if previous_library is not None
        else None
    )
    merged_extra = merge_preserved_provider_config(
        validated_extra, previous_extra, extra_fields
    )

    # 通过临时 LibraryHandle 构建 StorageProvider 校验扫描根（存在性、不重叠）。
    probe_lib = MediaLibrary(
        id=previous_library.id if previous_library is not None else 0,
        name=previous_library.name if previous_library is not None else "__probe__",
        connection=connection,
        provider_key=connection.provider_key,
        library_mode=LIBRARY_MODE_EXTERNAL_SCAN,
        content_kind=LIBRARY_CONTENT_KIND_VIDEO,
        library_config={**merged_extra, "scan_roots": _serialize_scan_roots(parsed_roots)},
    )
    try:
        storage = MEDIA_PROVIDER_REGISTRY.storage_for(library_handle_for(probe_lib))
        if not supports_external_scan_storage(storage):
            raise ApiError(
                422,
                "external_scan_unsupported",
                "该存储提供方未实现外部扫描原语",
                {"provider_key": connection.provider_key},
            )
        validated_roots = tuple(storage.validate_scan_roots(scan_roots=parsed_roots))
    except ProviderOperationError as exc:
        raise provider_error(exc, include_details=False) from exc

    return {
        **merged_extra,
        "scan_roots": _serialize_scan_roots(validated_roots),
    }


def _create_legacy_managed_library(
    payload: MediaLibraryCreateRequest,
) -> MediaLibraryResource:
    """兼容旧客户端：仅传 provider_key + provider_config + auth_session_id 创建托管库。"""
    name = _validate_name(payload.name)
    provider_key = (payload.provider_key or "").strip()
    if not provider_key:
        raise ApiError(
            422, "invalid_media_library_provider", "provider_key cannot be empty"
        )
    bundle = require_media_provider(provider_key)
    raw_cfg = payload.provider_config if payload.provider_config is not None else {}
    if not isinstance(raw_cfg, dict):
        raise ApiError(
            422,
            "invalid_media_library_provider_config",
            "provider_config must be an object",
        )
    _ensure_name_available(name)

    if is_v21_connection_bundle(bundle):
        conn_keys = {f.key for f in bundle.connection_config_fields}
        lib_keys = {f.key for f in getattr(bundle, "managed_library_config_fields", ())}
        unknown = sorted(set(raw_cfg) - (conn_keys | lib_keys))
        if unknown:
            raise ApiError(
                422,
                "invalid_media_library_provider_config",
                "provider_config contains unknown fields",
                {"fields": unknown},
            )
        conn_submitted = {k: v for k, v in raw_cfg.items() if k in conn_keys}
        lib_submitted = {k: v for k, v in raw_cfg.items() if k in lib_keys}
        conn_merged, login_session_id = storage_connection_service._merge_login_session(
            provider_key=provider_key,
            bundle=bundle,
            auth_session_id=payload.auth_session_id,
            submitted_config=conn_submitted,
        )
        conn_cfg, account_key = storage_connection_service._prepare_connection_config(
            bundle, conn_merged, None
        )
        connection: StorageConnection | None = None
        if account_key is not None:
            connection = StorageConnection.get_or_none(
                StorageConnection.provider_key == provider_key,
                StorageConnection.account_key == account_key,
            )
        connection_created = False
        if connection is None:
            from src.model.playback.libraries import _allocate_connection_name

            connection = StorageConnection.create(
                name=_allocate_connection_name(name),
                provider_key=provider_key,
                connection_config=conn_cfg,
                account_key=account_key,
            )
            connection_created = True
        else:
            merged_conn_cfg, merged_account_key = (
                storage_connection_service._prepare_connection_config(
                    bundle, conn_merged, connection
                )
            )
            connection.connection_config = merged_conn_cfg
            connection.account_key = merged_account_key
            connection.save(
                only=[
                    StorageConnection.connection_config,
                    StorageConnection.account_key,
                    StorageConnection.updated_at,
                ]
            )
        try:
            lib_cfg = _prepare_managed_library_config(
                bundle=bundle,
                connection=connection,
                submitted_config=lib_submitted,
                previous_library=None,
            )
        except Exception:
            if (
                connection_created
                and not MediaLibrary.select()
                .where(MediaLibrary.connection == connection.id)
                .exists()
            ):
                connection.delete_instance()
            raise
        library = MediaLibrary.create(
            name=name,
            connection=connection,
            provider_key=provider_key,
            library_mode=LIBRARY_MODE_MANAGED,
            content_kind=None,
            library_config=lib_cfg,
            default_view_mode=payload.default_view_mode,
        )
        if login_session_id is not None:
            media_library_login_service.delete_login_session(login_session_id)
        return _to_library_resource(library)

    # 旧版 v18–v20 bundle 路径
    merged_cfg, login_session_id = storage_connection_service._merge_login_session(
        provider_key=provider_key,
        bundle=bundle,
        auth_session_id=payload.auth_session_id,
        submitted_config=dict(raw_cfg),
    )
    fields = tuple(bundle.library_config_fields)
    validated = validate_provider_config(
        merged_cfg,
        fields,
        error_code="invalid_media_library_provider_config",
    )
    try:
        prepared = bundle.prepare_library(submitted_config=validated, previous=None)
    except ProviderOperationError as exc:
        raise provider_error(exc, include_details=False) from exc
    if not isinstance(prepared.provider_config, dict):
        raise ApiError(502, "provider_invalid_response", "媒体提供方返回了无效配置")
    library = MediaLibrary.create(
        name=name,
        provider_key=provider_key,
        library_mode=LIBRARY_MODE_MANAGED,
        content_kind=None,
        library_config=dict(prepared.provider_config),
        account_key=prepared.account_key,
        default_view_mode=payload.default_view_mode,
    )
    if login_session_id is not None:
        media_library_login_service.delete_login_session(login_session_id)
    return _to_library_resource(library)


def list_libraries(
    *,
    mode: str | None = None,
    content_kind: str | None = None,
    include_stats: bool = False,
) -> list[MediaLibraryResource]:
    query = (
        MediaLibrary.select(MediaLibrary, StorageConnection)
        .join(StorageConnection)
        .order_by(MediaLibrary.created_at.desc(), MediaLibrary.id.desc())
    )
    if mode is not None:
        if mode not in VALID_LIBRARY_MODES:
            raise ApiError(422, "invalid_media_library_mode", "无效的媒体库模式")
        query = query.where(MediaLibrary.library_mode == mode)
    if content_kind is not None:
        if content_kind not in VALID_LIBRARY_CONTENT_KINDS:
            raise ApiError(
                422, "invalid_media_library_content_kind", "无效的媒体库内容类型"
            )
        query = query.where(MediaLibrary.content_kind == content_kind)
    libraries = list(query)
    active_scans = _active_scan_runs_by_library()
    stats_map: dict[int, dict[str, int]] = {}
    covers_map: dict[int, list[ImageResource]] = {}
    if include_stats and libraries:
        stats_map, covers_map = _library_stats(libraries)
    return [
        _to_library_resource(
            library,
            active_scans=active_scans,
            stats=stats_map.get(
                library.id,
                {
                    "item_count": 0,
                    "valid_media_count": 0,
                    "invalid_media_count": 0,
                    "unmatched_count": 0,
                },
            )
            if include_stats
            else None,
            preview_covers=covers_map.get(library.id, []) if include_stats else None,
        )
        for library in libraries
    ]


def get_library(
    library_id: int, *, include_stats: bool = True
) -> MediaLibraryResource:
    library = (
        MediaLibrary.select(MediaLibrary, StorageConnection)
        .join(StorageConnection)
        .where(MediaLibrary.id == library_id)
        .get_or_none()
    )
    if library is None:
        raise ApiError(
            404,
            "media_library_not_found",
            "Media library not found",
            {"library_id": library_id},
        )
    active_scans = _active_scan_runs_by_library()
    stats_map, covers_map = _library_stats([library]) if include_stats else ({}, {})
    return _to_library_resource(
        library,
        active_scans=active_scans,
        stats=stats_map.get(
            library.id,
            {
                "item_count": 0,
                "valid_media_count": 0,
                "invalid_media_count": 0,
                "unmatched_count": 0,
            },
        )
        if include_stats
        else None,
        preview_covers=covers_map.get(library.id, []) if include_stats else None,
    )


def storage_space_usages() -> dict[int, StorageSpaceUsage]:
    """按存储连接缓存读取容量并映射到各媒体库。"""
    return storage_connection_service.space_usages_by_library()


def list_provider_catalog() -> list[dict[str, Any]]:
    """兼容既有 /media-libraries/providers 接口，同时附带 v21 拆层元数据。"""
    entries = []
    for bundle in MEDIA_PROVIDER_REGISTRY.list_bundles():
        downloads = bundle.downloads
        login_spec = getattr(bundle, "connection_login", None) or getattr(
            bundle, "library_login", None
        )
        conn_fields = (
            tuple(bundle.connection_config_fields)
            if is_v21_connection_bundle(bundle)
            else ()
        )
        managed_fields = (
            tuple(getattr(bundle, "managed_library_config_fields", ()))
            if is_v21_connection_bundle(bundle)
            else tuple(bundle.library_config_fields)
        )
        legacy_combined_fields = (
            (*conn_fields, *managed_fields)
            if is_v21_connection_bundle(bundle)
            else tuple(bundle.library_config_fields)
        )
        scan_fields = tuple(getattr(bundle, "external_scan_config_fields", ()))
        entries.append(
            {
                "provider_key": bundle.provider_key,
                "display_name": localize_provider_bundle(bundle),
                "library_config_fields": [
                    localize_config_field(field) for field in legacy_combined_fields
                ],
                "connection_config_fields": [
                    localize_config_field(field) for field in conn_fields
                ],
                "managed_library_config_fields": [
                    localize_config_field(field) for field in managed_fields
                ],
                "supports_external_scan": supports_external_scan_bundle(bundle),
                "supports_external_scan_sidecars": supports_external_scan_sidecars_bundle(
                    bundle
                ),
                "external_scan_config_fields": [
                    localize_config_field(field) for field in scan_fields
                ],
                "playback_deliveries": list(bundle.playback_deliveries),
                "library_login": None if login_spec is None else asdict(login_spec),
                "download_config_fields": (
                    None
                    if downloads is None
                    else [
                        localize_config_field(field) for field in downloads.config_fields
                    ]
                ),
            }
        )
    return entries


def create_library(payload: MediaLibraryCreateRequest) -> MediaLibraryResource:
    if payload.connection_id is None:
        if payload.library_mode != LIBRARY_MODE_MANAGED:
            raise ApiError(
                422,
                "invalid_media_library_connection",
                "创建外部扫描媒体库必须指定存储连接 connection_id",
            )
        return _create_legacy_managed_library(payload)

    name = _validate_name(payload.name)
    connection = require_connection(payload.connection_id)
    bundle = require_media_provider(connection.provider_key)
    library_mode = payload.library_mode
    content_kind = payload.content_kind
    if library_mode == LIBRARY_MODE_MANAGED and content_kind is not None:
        raise ApiError(
            422,
            "invalid_media_library_content_kind",
            "托管媒体库不支持指定 content_kind",
        )
    if library_mode == LIBRARY_MODE_EXTERNAL_SCAN and (
        content_kind not in VALID_LIBRARY_CONTENT_KINDS
    ):
        raise ApiError(
            422,
            "invalid_media_library_content_kind",
            "外部扫描媒体库必须指定内容类型（jav 或 video）",
        )
    if payload.default_view_mode not in VALID_LIBRARY_VIEW_MODES:
        raise ApiError(422, "invalid_media_library_view_mode", "无效的默认视图模式")

    submitted_config = (
        payload.library_config
        if payload.library_config is not None
        else (payload.provider_config or {})
    )
    if not isinstance(submitted_config, dict):
        raise ApiError(
            422,
            "invalid_media_library_provider_config",
            "library_config must be an object",
        )

    if library_mode == LIBRARY_MODE_MANAGED:
        library_config = _prepare_managed_library_config(
            bundle=bundle,
            connection=connection,
            submitted_config=submitted_config,
            previous_library=None,
        )
        scan_settings: dict[str, Any] = {}
    else:
        library_config = _prepare_scan_library_config(
            bundle=bundle,
            connection=connection,
            submitted_config=submitted_config,
            previous_library=None,
        )
        scan_settings = normalize_scan_settings(
            provider_key=connection.provider_key,
            content_kind=content_kind,  # type: ignore[arg-type]
            submitted=payload.scan_settings,
        )

    _ensure_name_available(name)
    library = MediaLibrary.create(
        name=name,
        connection=connection,
        provider_key=connection.provider_key,
        library_mode=library_mode,
        content_kind=content_kind,
        library_config=library_config,
        scan_settings=scan_settings,
        default_view_mode=payload.default_view_mode,
    )
    if library_mode == LIBRARY_MODE_EXTERNAL_SCAN:
        from src.service.playback import external_scan_service

        try:
            external_scan_service.enqueue_scan(library.id, trigger_type="internal")
        except Exception as exc:
            logger.warning(
                "Auto-enqueue initial external scan failed library_id={} detail={}",
                library.id,
                exc,
            )
    return _to_library_resource(library)


def update_library(
    library_id: int,
    payload: MediaLibraryUpdateRequest,
) -> MediaLibraryResource:
    with media_operation_lock(LIBRARY_LOCK, library_id):
        library = require_library(library_id)
        update_data = payload.model_dump(exclude_unset=True, by_alias=False)
        if not update_data:
            raise ApiError(
                422,
                "empty_media_library_update",
                "At least one field must be provided",
            )
        # 禁止修改所属连接、模式与内容类型。
        for immutable_field, current_val in (
            ("connection_id", library.connection_id),
            ("library_mode", library.library_mode),
            ("content_kind", library.content_kind),
        ):
            if (
                immutable_field in update_data
                and update_data[immutable_field] != current_val
            ):
                raise ApiError(
                    422,
                    "media_library_immutable_field",
                    f"媒体库创建后不允许修改 {immutable_field}",
                    {"field": immutable_field},
                )

        if "name" in update_data and update_data["name"] is not None:
            name = _validate_name(update_data["name"])
            if name != library.name:
                _ensure_name_available(name, exclude_library_id=library.id)
            library.name = name

        if (
            "default_view_mode" in update_data
            and update_data["default_view_mode"] is not None
        ):
            if update_data["default_view_mode"] not in VALID_LIBRARY_VIEW_MODES:
                raise ApiError(
                    422, "invalid_media_library_view_mode", "无效的默认视图模式"
                )
            library.default_view_mode = update_data["default_view_mode"]

        if "scan_settings" in update_data and update_data["scan_settings"] is not None:
            if library.library_mode != LIBRARY_MODE_EXTERNAL_SCAN:
                raise ApiError(
                    422,
                    "invalid_scan_settings",
                    "仅外部扫描媒体库支持配置 scan_settings",
                )
            library.scan_settings = normalize_scan_settings(
                provider_key=library.provider_key,
                content_kind=library.content_kind or LIBRARY_CONTENT_KIND_VIDEO,
                submitted=update_data["scan_settings"],
                previous=library.scan_settings,
            )

        login_session_id = None
        config_submitted_key = (
            "library_config"
            if "library_config" in update_data
            else ("provider_config" if "provider_config" in update_data else None)
        )
        config_updated = (
            config_submitted_key is not None or payload.auth_session_id is not None
        )
        if config_updated:
            bundle = require_media_provider(library.provider_key)
            raw_cfg = (
                update_data.get(config_submitted_key)
                if config_submitted_key is not None
                else {}
            )
            if not isinstance(raw_cfg, dict):
                raise ApiError(
                    422,
                    "invalid_media_library_provider_config",
                    "library_config must be an object",
                )
            if library.library_mode == LIBRARY_MODE_EXTERNAL_SCAN:
                library.library_config = _prepare_scan_library_config(
                    bundle=bundle,
                    connection=library.connection,
                    submitted_config=raw_cfg,
                    previous_library=library,
                )
            elif is_v21_connection_bundle(bundle) and (
                config_submitted_key == "provider_config"
                or payload.auth_session_id is not None
            ):
                # 兼容旧客户端通过 PATCH /media-libraries/{id} 一并提交连接凭据与库目录。
                conn_keys = {f.key for f in bundle.connection_config_fields}
                lib_keys = {
                    f.key for f in getattr(bundle, "managed_library_config_fields", ())
                }
                unknown = sorted(set(raw_cfg) - (conn_keys | lib_keys))
                if unknown:
                    raise ApiError(
                        422,
                        "invalid_media_library_provider_config",
                        "provider_config contains unknown fields",
                        {"fields": unknown},
                    )
                conn_part = {k: v for k, v in raw_cfg.items() if k in conn_keys}
                lib_part = {k: v for k, v in raw_cfg.items() if k in lib_keys}
                if conn_part or payload.auth_session_id is not None:
                    conn_merged, login_session_id = (
                        storage_connection_service._merge_login_session(
                            provider_key=library.provider_key,
                            bundle=bundle,
                            auth_session_id=payload.auth_session_id,
                            submitted_config=conn_part,
                        )
                    )
                    conn_cfg, account_key = (
                        storage_connection_service._prepare_connection_config(
                            bundle, conn_merged, library.connection
                        )
                    )
                    storage_connection_service._ensure_account_available(
                        library.provider_key,
                        account_key,
                        exclude_connection_id=library.connection_id,
                    )
                    conn = library.connection
                    conn.connection_config = conn_cfg
                    conn.account_key = account_key
                    conn.save()
                    storage_connection_service.forget_space_usage(conn.id)
                if lib_part:
                    library.library_config = _prepare_managed_library_config(
                        bundle=bundle,
                        connection=library.connection,
                        submitted_config=lib_part,
                        previous_library=library,
                    )
            elif is_v21_connection_bundle(bundle):
                library.library_config = _prepare_managed_library_config(
                    bundle=bundle,
                    connection=library.connection,
                    submitted_config=raw_cfg,
                    previous_library=library,
                )
            else:
                # 旧版 v18–v20 bundle 路径
                merged_cfg, login_session_id = (
                    storage_connection_service._merge_login_session(
                        provider_key=library.provider_key,
                        bundle=bundle,
                        auth_session_id=payload.auth_session_id,
                        submitted_config=dict(raw_cfg),
                    )
                )
                fields = tuple(bundle.library_config_fields)
                validated = validate_provider_config(
                    merged_cfg,
                    fields,
                    error_code="invalid_media_library_provider_config",
                )
                merged = merge_preserved_provider_config(
                    validated, library.effective_provider_config, fields
                )
                try:
                    prepared = bundle.prepare_library(
                        submitted_config=merged,
                        previous=library_handle_for(library),
                    )
                except ProviderOperationError as exc:
                    raise provider_error(exc, include_details=False) from exc
                conn = library.connection
                existing_conn_keys = set((conn.connection_config or {}).keys())
                prepared_cfg = dict(prepared.provider_config)
                if existing_conn_keys:
                    conn_updates = {
                        k: v for k, v in prepared_cfg.items() if k in existing_conn_keys
                    }
                    lib_updates = {
                        k: v for k, v in prepared_cfg.items() if k not in existing_conn_keys
                    }
                    conn.connection_config = {
                        **dict(conn.connection_config or {}),
                        **conn_updates,
                    }
                    conn.account_key = prepared.account_key
                    conn.save(
                        only=[
                            StorageConnection.connection_config,
                            StorageConnection.account_key,
                            StorageConnection.updated_at,
                        ]
                    )
                    library.library_config = lib_updates
                else:
                    library.library_config = prepared_cfg
                    if prepared.account_key != conn.account_key:
                        conn.account_key = prepared.account_key
                        conn.save(
                            only=[
                                StorageConnection.account_key,
                                StorageConnection.updated_at,
                            ]
                        )

        library.save()
        if config_updated:
            DownloadClient.update(
                quota_exhausted_until=None,
                quota_exhausted_reason=None,
            ).where(DownloadClient.library == library.id).execute()
            storage_connection_service.forget_space_usage(library.connection_id)
        if login_session_id is not None:
            media_library_login_service.delete_login_session(login_session_id)
        return _to_library_resource(library)


def delete_library(library_id: int, *, purge_index: bool = False) -> None:
    with media_operation_lock(LIBRARY_LOCK, library_id):
        library = require_library(library_id)
        has_media = Media.select().where(Media.library == library.id).exists()
        has_clients = (
            DownloadClient.select().where(DownloadClient.library == library.id).exists()
        )
        if library.library_mode == LIBRARY_MODE_EXTERNAL_SCAN:
            if has_clients:
                raise ApiError(
                    409,
                    "media_library_in_use",
                    "Media library is still referenced",
                    {"library_id": library.id},
                )
            if has_media and not purge_index:
                raise ApiError(
                    409,
                    "media_library_in_use",
                    "外部扫描媒体库仍包含索引记录，请确认仅清除索引后再删除（不会删除外部原文件）",
                    {"library_id": library.id, "can_purge_index": True},
                )
            # 外部扫描库删库只删数据库索引、关联图片/向量与孤立 VideoItem，严禁调用 storage.delete_media！
            from src.config.optional_services import image_search_enabled
            from src.model import LibraryFolderMeta, MediaThumbnail
            from src.service.catalog import (
                image_cleanup_service,
                movie_subscription_service,
                movie_subtitle_service,
            )
            from src.service.playback import media_thumbnail_storage

            obsolete_image_paths: set[str] = set()
            obsolete_subtitles: list[tuple[Movie, str]] = []
            vector_media_ids: list[int] = []
            with get_database().atomic():
                medias = list(
                    Media.select().where(Media.library == library.id)
                )
                media_ids = [media.id for media in medias]
                movie_numbers = sorted(
                    {media.movie_number for media in medias if media.movie_number}
                )
                video_ids = sorted(
                    {
                        media.video_item_id
                        for media in medias
                        if media.video_item_id is not None
                    }
                )
                vector_media_ids = [
                    media.id for media in medias if media.movie_number
                ]
                orphan_image_ids: set[int] = {
                    media.preview_image_id
                    for media in medias
                    if media.preview_image_id is not None
                }
                if media_ids:
                    orphan_image_ids.update(
                        image_id
                        for (image_id,) in MediaThumbnail.select(
                            MediaThumbnail.image_id
                        )
                        .where(MediaThumbnail.media.in_(media_ids))
                        .tuples()
                    )
                orphan_image_ids.update(
                    image_id
                    for (image_id,) in LibraryFolderMeta.select(
                        LibraryFolderMeta.cover_image_id
                    )
                    .where(
                        LibraryFolderMeta.library == library.id,
                        LibraryFolderMeta.cover_image.is_null(False),
                    )
                    .tuples()
                )
                for media in medias:
                    media_thumbnail_storage.archive_media_thumbnails(media)

                library.delete_instance()

                if video_ids:
                    still_referenced = {
                        int(video_id)
                        for (video_id,) in (
                            Media.select(Media.video_item)
                            .where(Media.video_item.in_(video_ids))
                            .distinct()
                            .tuples()
                        )
                    }
                    orphan_video_ids = [
                        vid for vid in video_ids if vid not in still_referenced
                    ]
                    if orphan_video_ids:
                        orphan_image_ids.update(
                            image_id
                            for (image_id,) in VideoItem.select(
                                VideoItem.cover_image_id
                            )
                            .where(
                                VideoItem.id.in_(orphan_video_ids),
                                VideoItem.cover_image.is_null(False),
                            )
                            .tuples()
                        )
                        VideoItem.delete().where(
                            VideoItem.id.in_(orphan_video_ids)
                        ).execute()

                if movie_numbers:
                    still_has_media = {
                        movie_number
                        for (movie_number,) in (
                            Media.select(Media.movie)
                            .where(Media.movie.in_(movie_numbers))
                            .distinct()
                            .tuples()
                        )
                    }
                    lost_movie_numbers = [
                        num for num in movie_numbers if num not in still_has_media
                    ]
                    if lost_movie_numbers:
                        lost_movie_ids = [
                            int(movie_id)
                            for (movie_id,) in Movie.select(Movie.id)
                            .where(Movie.movie_number.in_(lost_movie_numbers))
                            .tuples()
                        ]
                        if lost_movie_ids:
                            movie_subscription_service.reset_search_state(
                                lost_movie_ids, media_replacement=True
                            )

                if orphan_image_ids:
                    for image in Image.select().where(Image.id.in_(orphan_image_ids)):
                        obsolete_image_paths |= (
                            image_cleanup_service.delete_image_record_if_unused(image)
                        )

                obsolete_subtitles = (
                    movie_subtitle_service.delete_external_scan_subtitle_records_for_library(
                        library.id
                    )
                )

            image_cleanup_service.delete_obsolete_image_files(obsolete_image_paths)
            movie_subtitle_service.remove_subtitle_files(obsolete_subtitles)
            if vector_media_ids and image_search_enabled():
                from src.service.discovery.qdrant_store import (
                    get_qdrant_thumbnail_store,
                )

                store = get_qdrant_thumbnail_store()
                for media_id in vector_media_ids:
                    try:
                        store.delete_by_media_id(media_id)
                    except Exception as exc:
                        logger.warning(
                            "Delete media vectors after library purge failed media_id={} detail={}",
                            media_id,
                            exc,
                        )
            storage_connection_service.forget_space_usage(library.connection_id)
            return

        if has_media or has_clients:
            raise ApiError(
                409,
                "media_library_in_use",
                "Media library is still referenced",
                {"library_id": library.id},
            )
        storage_connection_service.forget_space_usage(library.connection_id)
        library.delete_instance()


__all__ = [
    "EXTERNAL_LIBRARY_SCAN_TASK_KEY",
    "SPACE_USAGE_CACHE_TTL_SECONDS",
    "create_library",
    "default_scan_settings",
    "delete_library",
    "get_library",
    "list_libraries",
    "list_provider_catalog",
    "normalize_scan_settings",
    "parse_scan_roots",
    "storage_space_usages",
    "supports_external_scan_sidecars",
    "update_library",
]
