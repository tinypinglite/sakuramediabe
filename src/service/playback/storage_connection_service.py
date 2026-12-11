"""存储连接（StorageConnection）CRUD、登录会话整合、目录浏览、连接探测与空间缓存。"""

from __future__ import annotations

import threading
import time
from dataclasses import asdict
from typing import Any

from loguru import logger
from peewee import fn

from src.common.errors import ApiError
from src.model import (
    DownloadClient,
    MediaLibrary,
    StorageConnection,
)
from src.plugins.i18n import localize_config_field, localize_provider_bundle
from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_REGISTRY,
    PreparedConnection,
    ProviderDiagnosticReport,
    ProviderOperationError,
    ProviderUnavailableError,
    StorageSpaceUsage,
    is_v21_connection_bundle,
    supports_connection_ops,
    supports_external_scan_bundle,
    supports_external_scan_sidecars_bundle,
    supports_space_usage,
)
from src.schema.playback.storage_connections import (
    StorageConnectionBrowseRequest,
    StorageConnectionBrowseResponse,
    StorageConnectionCreateRequest,
    StorageConnectionDiagnosticCheckResource,
    StorageConnectionResource,
    StorageConnectionSpaceUsageResource,
    StorageConnectionTestResponse,
    StorageConnectionUpdateRequest,
    StorageProviderCatalogResource,
)
from src.schema.transfers.media_import import ImportBrowseEntryResource
from src.service.helpers import ensure_unique_name
from src.service.playback import media_library_login_service
from src.service.playback.operation_locks import (
    STORAGE_CONNECTION_LOCK,
    media_operation_lock,
)
from src.service.playback.provider_helpers import (
    connection_handle_for,
    connection_ops,
    library_handle_for,
    mask_secret_provider_config,
    merge_preserved_provider_config,
    provider_error,
    require_connection,
    require_media_provider,
    validate_provider_config,
)

SPACE_USAGE_CACHE_TTL_SECONDS = 300
_SPACE_USAGE_CACHE: dict[int, tuple[float, StorageSpaceUsage]] = {}
_SPACE_USAGE_CACHE_LOCK = threading.Lock()


def _validate_name(name: str) -> str:
    normalized = (name or "").strip()
    if not normalized:
        raise ApiError(
            422,
            "invalid_storage_connection_name",
            "存储连接名称不能为空",
        )
    return normalized


def _ensure_name_available(
    name: str, *, exclude_connection_id: int | None = None
) -> None:
    ensure_unique_name(
        StorageConnection,
        name,
        exclude_id=exclude_connection_id,
        error_code="storage_connection_name_conflict",
        error_message="存储连接名称已存在",
    )


def _ensure_account_available(
    provider_key: str,
    account_key: str | None,
    *,
    exclude_connection_id: int | None = None,
) -> None:
    normalized = (account_key or "").strip()
    if not normalized:
        return
    query = StorageConnection.select(StorageConnection.id).where(
        StorageConnection.provider_key == provider_key,
        StorageConnection.account_key == normalized,
    )
    if exclude_connection_id is not None:
        query = query.where(StorageConnection.id != exclude_connection_id)
    if query.exists():
        raise ApiError(
            409,
            "storage_connection_account_conflict",
            "该账号已存在存储连接，请直接在该连接下新建媒体库",
            {"provider_key": provider_key, "account_key": normalized},
        )


def _connection_config_fields(bundle) -> tuple:
    if is_v21_connection_bundle(bundle):
        return tuple(bundle.connection_config_fields)
    return ()


def _managed_library_config_fields(bundle) -> tuple:
    if is_v21_connection_bundle(bundle):
        return tuple(getattr(bundle, "managed_library_config_fields", ()))
    return tuple(getattr(bundle, "library_config_fields", ()))


def _external_scan_config_fields(bundle) -> tuple:
    return tuple(getattr(bundle, "external_scan_config_fields", ()))


def _connection_login_spec(bundle):
    return getattr(bundle, "connection_login", None) or getattr(
        bundle, "library_login", None
    )


def _submitted_config(raw: object) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ApiError(
            422,
            "invalid_storage_connection_config",
            "connection_config must be an object",
        )
    return dict(raw)


def _merge_login_session(
    *,
    provider_key: str,
    bundle,
    auth_session_id: str | None,
    submitted_config: dict[str, Any],
) -> tuple[dict[str, Any], str | None]:
    if auth_session_id is None:
        return submitted_config, None
    login_spec = _connection_login_spec(bundle)
    if login_spec is None:
        raise ApiError(422, "provider_login_unsupported", "该存储提供方不支持网页登录")
    managed_keys = set(login_spec.managed_config_keys)
    conflicts = sorted(set(submitted_config) & managed_keys)
    if conflicts:
        raise ApiError(
            422,
            "media_library_login_managed_config_conflict",
            "使用网页登录时不能提交由登录管理的配置字段",
            {"fields": conflicts},
        )
    session = media_library_login_service.get_login_session(
        auth_session_id,
        provider_key=provider_key,
    )
    merged = {
        key: value for key, value in session.provider_config.items() if key in managed_keys
    }
    merged.update(submitted_config)
    return merged, session.id


def _prepare_connection_config(
    bundle,
    submitted_config: dict[str, Any],
    previous_connection: StorageConnection | None,
) -> tuple[dict[str, Any], str | None]:
    if not is_v21_connection_bundle(bundle):
        # 兼容 v18–v20 旧插件：连接级不维护独立字段，凭据仍保留在托管库配置阶段校验。
        if submitted_config:
            raise ApiError(
                422,
                "invalid_storage_connection_config",
                "该旧版存储提供方不支持独立的连接级配置",
            )
        return {}, (
            previous_connection.account_key if previous_connection is not None else None
        )
    fields = _connection_config_fields(bundle)
    validated = validate_provider_config(
        submitted_config,
        fields,
        error_code="invalid_storage_connection_config",
    )
    merged = merge_preserved_provider_config(
        validated,
        previous_connection.connection_config if previous_connection is not None else None,
        fields,
    )
    previous_handle = (
        connection_handle_for(previous_connection)
        if previous_connection is not None
        else None
    )
    try:
        prepared = bundle.prepare_connection(
            submitted_config=merged,
            previous=previous_handle,
        )
    except ProviderOperationError as exc:
        raise provider_error(exc, include_details=False) from exc
    if not isinstance(prepared, PreparedConnection) or not isinstance(
        prepared.connection_config, dict
    ):
        raise ApiError(502, "provider_invalid_response", "媒体提供方返回了无效连接配置")
    return dict(prepared.connection_config), (
        (prepared.account_key or "").strip() or None
    )


def forget_space_usage(connection_id: int) -> None:
    with _SPACE_USAGE_CACHE_LOCK:
        _SPACE_USAGE_CACHE.pop(connection_id, None)


def clear_space_usage_cache() -> None:
    with _SPACE_USAGE_CACHE_LOCK:
        _SPACE_USAGE_CACHE.clear()


def space_usage_for(connection: StorageConnection) -> StorageSpaceUsage | None:
    now = time.monotonic()
    with _SPACE_USAGE_CACHE_LOCK:
        cached = _SPACE_USAGE_CACHE.get(connection.id)
        if cached is not None and now - cached[0] < SPACE_USAGE_CACHE_TTL_SECONDS:
            return cached[1]
    usage: StorageSpaceUsage | None = None
    try:
        try:
            bundle = MEDIA_PROVIDER_REGISTRY.require(connection.provider_key)
        except ProviderUnavailableError:
            bundle = None
        if bundle is not None and supports_connection_ops(bundle):
            ops = MEDIA_PROVIDER_REGISTRY.connection_ops_for(
                connection_handle_for(connection)
            )
            usage = ops.get_space_usage()
        if usage is None:
            # 本地连接未配置 allowed_root_path 或兼容 v18–v20 旧插件时，回退借该连接下首个托管库查容量。
            candidate_libraries = list(
                MediaLibrary.select()
                .where(MediaLibrary.connection == connection.id)
                .order_by(MediaLibrary.id.asc())
            )
            candidate_libraries.sort(
                key=lambda item: (0 if item.library_mode == "managed" else 1, item.id)
            )
            for candidate_library in candidate_libraries:
                storage = MEDIA_PROVIDER_REGISTRY.storage_for(
                    library_handle_for(candidate_library)
                )
                if supports_space_usage(storage):
                    fallback_usage = storage.get_space_usage()
                    if isinstance(fallback_usage, StorageSpaceUsage):
                        usage = fallback_usage
                        break
    except (ProviderOperationError, ProviderUnavailableError):
        return None
    except Exception as exc:
        logger.warning(
            "Storage connection space query failed connection_id={} provider_key={} detail={}",
            connection.id,
            connection.provider_key,
            exc,
        )
        return None
    if not isinstance(usage, StorageSpaceUsage):
        return None
    with _SPACE_USAGE_CACHE_LOCK:
        _SPACE_USAGE_CACHE[connection.id] = (time.monotonic(), usage)
    return usage


def space_usages_by_library() -> dict[int, StorageSpaceUsage]:
    """按连接缓存读取空间容量并映射到各媒体库，供 /status/insights 使用。"""
    usage_by_conn: dict[int, StorageSpaceUsage] = {}
    for conn in StorageConnection.select().order_by(StorageConnection.id.asc()):
        usage = space_usage_for(conn)
        if usage is not None:
            usage_by_conn[conn.id] = usage
    result: dict[int, StorageSpaceUsage] = {}
    for library in MediaLibrary.select(MediaLibrary.id, MediaLibrary.connection):
        usage = usage_by_conn.get(library.connection_id)
        if usage is not None:
            result[library.id] = usage
    return result


def _to_connection_resource(
    connection: StorageConnection,
    *,
    library_count: int = 0,
    include_space_usage: bool = False,
) -> StorageConnectionResource:
    provider_display_name: str | None = None
    masked_config: dict[str, Any] = {}
    can_scan = False
    can_scan_sidecars = False
    can_browse = False
    try:
        bundle = MEDIA_PROVIDER_REGISTRY.require(connection.provider_key)
    except ProviderUnavailableError:
        bundle = None
    if bundle is not None:
        provider_display_name = localize_provider_bundle(bundle)
        masked_config = mask_secret_provider_config(
            connection.connection_config, _connection_config_fields(bundle)
        )
        can_scan = supports_external_scan_bundle(bundle)
        can_scan_sidecars = supports_external_scan_sidecars_bundle(bundle)
        can_browse = supports_connection_ops(bundle)
    space = space_usage_for(connection) if include_space_usage else None
    return StorageConnectionResource(
        id=connection.id,
        name=connection.name,
        provider_key=connection.provider_key,
        provider_display_name=provider_display_name,
        connection_config=masked_config,
        account_key=connection.account_key,
        library_count=library_count,
        supports_external_scan=can_scan,
        supports_external_scan_sidecars=can_scan_sidecars,
        supports_connection_browse=can_browse,
        space_usage=(
            None
            if space is None
            else StorageConnectionSpaceUsageResource(
                total_bytes=space.total_bytes,
                used_bytes=space.used_bytes,
                free_bytes=space.free_bytes,
            )
        ),
        created_at=connection.created_at,
        updated_at=connection.updated_at,
    )


def list_provider_catalog() -> list[StorageProviderCatalogResource]:
    entries: list[StorageProviderCatalogResource] = []
    for bundle in MEDIA_PROVIDER_REGISTRY.list_bundles():
        downloads = bundle.downloads
        login_spec = _connection_login_spec(bundle)
        entries.append(
            StorageProviderCatalogResource.model_validate(
                {
                    "provider_key": bundle.provider_key,
                    "display_name": localize_provider_bundle(bundle),
                    "connection_config_fields": [
                        localize_config_field(field)
                        for field in _connection_config_fields(bundle)
                    ],
                    "connection_login": None if login_spec is None else asdict(login_spec),
                    "managed_library_config_fields": [
                        localize_config_field(field)
                        for field in _managed_library_config_fields(bundle)
                    ],
                    "supports_external_scan": supports_external_scan_bundle(bundle),
                    "supports_external_scan_sidecars": supports_external_scan_sidecars_bundle(
                        bundle
                    ),
                    "external_scan_config_fields": [
                        localize_config_field(field)
                        for field in _external_scan_config_fields(bundle)
                    ],
                    "supports_connection_browse": supports_connection_ops(bundle),
                    "playback_deliveries": list(bundle.playback_deliveries),
                    "download_config_fields": (
                        None
                        if downloads is None
                        else [
                            localize_config_field(field)
                            for field in downloads.config_fields
                        ]
                    ),
                }
            )
        )
    return entries


def list_connections(
    *, include_space_usage: bool = False
) -> list[StorageConnectionResource]:
    counts = {
        int(conn_id): int(total or 0)
        for conn_id, total in (
            MediaLibrary.select(
                MediaLibrary.connection, fn.COUNT(MediaLibrary.id)
            )
            .group_by(MediaLibrary.connection)
            .tuples()
        )
    }
    connections = StorageConnection.select().order_by(
        StorageConnection.created_at.desc(), StorageConnection.id.desc()
    )
    return [
        _to_connection_resource(
            conn,
            library_count=counts.get(conn.id, 0),
            include_space_usage=include_space_usage,
        )
        for conn in connections
    ]


def get_connection(
    connection_id: int, *, include_space_usage: bool = False
) -> StorageConnectionResource:
    conn = require_connection(connection_id)
    library_count = (
        MediaLibrary.select().where(MediaLibrary.connection == conn.id).count()
    )
    return _to_connection_resource(
        conn,
        library_count=library_count,
        include_space_usage=include_space_usage,
    )


def create_connection(
    payload: StorageConnectionCreateRequest,
) -> StorageConnectionResource:
    name = _validate_name(payload.name)
    provider_key = (payload.provider_key or "").strip()
    if not provider_key:
        raise ApiError(
            422, "invalid_media_library_provider", "provider_key cannot be empty"
        )
    bundle = require_media_provider(provider_key)
    submitted_config, login_session_id = _merge_login_session(
        provider_key=provider_key,
        bundle=bundle,
        auth_session_id=payload.auth_session_id,
        submitted_config=_submitted_config(payload.connection_config),
    )
    connection_config, account_key = _prepare_connection_config(
        bundle, submitted_config, None
    )
    _ensure_name_available(name)
    _ensure_account_available(provider_key, account_key)
    connection = StorageConnection.create(
        name=name,
        provider_key=provider_key,
        connection_config=connection_config,
        account_key=account_key,
    )
    if login_session_id is not None:
        media_library_login_service.delete_login_session(login_session_id)
    return _to_connection_resource(connection, library_count=0)


def update_connection(
    connection_id: int,
    payload: StorageConnectionUpdateRequest,
) -> StorageConnectionResource:
    with media_operation_lock(STORAGE_CONNECTION_LOCK, connection_id):
        connection = require_connection(connection_id)
        update_data = payload.model_dump(exclude_unset=True, by_alias=False)
        if not update_data:
            raise ApiError(
                422,
                "empty_storage_connection_update",
                "At least one field must be provided",
            )
        forget_space_usage(connection.id)
        if "name" in update_data and update_data["name"] is not None:
            name = _validate_name(update_data["name"])
            if name != connection.name:
                _ensure_name_available(name, exclude_connection_id=connection.id)
            connection.name = name

        login_session_id = None
        config_updated = (
            "connection_config" in update_data or payload.auth_session_id is not None
        )
        if config_updated:
            bundle = require_media_provider(connection.provider_key)
            submitted_config, login_session_id = _merge_login_session(
                provider_key=connection.provider_key,
                bundle=bundle,
                auth_session_id=payload.auth_session_id,
                submitted_config=_submitted_config(
                    update_data.get("connection_config") or {}
                ),
            )
            connection_config, account_key = _prepare_connection_config(
                bundle, submitted_config, connection
            )
            _ensure_account_available(
                connection.provider_key,
                account_key,
                exclude_connection_id=connection.id,
            )
            connection.connection_config = connection_config
            connection.account_key = account_key
        connection.save()

        if config_updated:
            # 更新网盘连接凭据后，清理该连接下所有托管库关联下载器的旧配额冷却。
            library_ids = [
                int(row.id)
                for row in MediaLibrary.select(MediaLibrary.id).where(
                    MediaLibrary.connection == connection.id
                )
            ]
            if library_ids:
                DownloadClient.update(
                    quota_exhausted_until=None,
                    quota_exhausted_reason=None,
                ).where(DownloadClient.library.in_(library_ids)).execute()

        if login_session_id is not None:
            media_library_login_service.delete_login_session(login_session_id)
        forget_space_usage(connection.id)
        library_count = (
            MediaLibrary.select()
            .where(MediaLibrary.connection == connection.id)
            .count()
        )
        return _to_connection_resource(connection, library_count=library_count)


def delete_connection(connection_id: int) -> None:
    with media_operation_lock(STORAGE_CONNECTION_LOCK, connection_id):
        connection = require_connection(connection_id)
        if MediaLibrary.select().where(MediaLibrary.connection == connection.id).exists():
            raise ApiError(
                409,
                "storage_connection_in_use",
                "该存储连接下仍存在媒体库，无法删除",
                {"connection_id": connection.id},
            )
        forget_space_usage(connection.id)
        connection.delete_instance()


def test_connection(connection_id: int) -> StorageConnectionTestResponse:
    connection = require_connection(connection_id)
    ops = connection_ops(connection)
    try:
        report = ops.test_connection()
    except ProviderOperationError as exc:
        raise provider_error(exc, operation="test_connection") from exc
    if not isinstance(report, ProviderDiagnosticReport):
        raise ApiError(502, "provider_invalid_response", "媒体提供方返回了无效诊断结果")
    return StorageConnectionTestResponse(
        status=report.status,
        checks=[
            StorageConnectionDiagnosticCheckResource(
                key=check.key,
                status=check.status,
                code=check.code,
                message=check.message,
                details=dict(check.details) if check.details is not None else None,
            )
            for check in report.checks
        ],
    )


def browse_connection(
    connection_id: int,
    payload: StorageConnectionBrowseRequest,
) -> StorageConnectionBrowseResponse:
    connection = require_connection(connection_id)
    ops = connection_ops(connection)
    try:
        page = ops.browse(
            parent_ref=payload.parent_ref,
            cursor=payload.cursor,
            limit=payload.limit,
        )
    except ProviderOperationError as exc:
        raise provider_error(exc, operation="browse") from exc
    return StorageConnectionBrowseResponse(
        connection_id=connection.id,
        entries=[
            ImportBrowseEntryResource(
                source_ref=dict(entry.source_ref),
                name=entry.name,
                entry_type=entry.entry_type,
                size_bytes=entry.size_bytes,
                modified_at=entry.modified_at,
                is_video=entry.is_video,
            )
            for entry in page.entries
        ],
        next_cursor=page.next_cursor,
    )


__all__ = [
    "SPACE_USAGE_CACHE_TTL_SECONDS",
    "browse_connection",
    "clear_space_usage_cache",
    "create_connection",
    "delete_connection",
    "forget_space_usage",
    "get_connection",
    "list_connections",
    "list_provider_catalog",
    "space_usage_for",
    "space_usages_by_library",
    "test_connection",
    "update_connection",
]
