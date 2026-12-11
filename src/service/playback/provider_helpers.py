from collections.abc import Callable, Collection, Sequence
from copy import deepcopy
from datetime import timezone
from pathlib import Path, PurePosixPath
from typing import Any

from fastapi import Response

from src.common.errors import ApiError
from src.common.runtime_time import to_db_utc_naive
from src.model import Media, MediaLibrary
from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_REGISTRY,
    ConfigField,
    LibraryHandle,
    MediaHandle,
    PlaybackContext,
    PlaybackDelivery,
    ProviderOperationError,
    ProviderUnavailableError,
)
from src.service.helpers import require_by_id

PROVIDER_ERROR_STATUS_CODES: dict[str, int] = {
    "invalid_config": 422,
    "authentication_failed": 401,
    "source_not_found": 404,
    "task_not_managed": 409,
    "source_blacklisted": 422,
    "quota_exceeded": 429,
    "unsupported": 422,
    "unavailable": 503,
}


def provider_error(
    exc: ProviderOperationError,
    *,
    operation: str | None = None,
    include_details: bool = True,
) -> ApiError:
    """将插件侧 ProviderOperationError 映射为统一 ApiError。"""
    status_code = PROVIDER_ERROR_STATUS_CODES.get(exc.code, 502)
    details: dict[str, Any] | None = None
    if include_details:
        details = {
            "provider_key": exc.provider_key,
            "operation": operation or exc.operation,
        }
        if exc.reset_at is not None:
            details["reset_at"] = (
                to_db_utc_naive(exc.reset_at).replace(tzinfo=timezone.utc).isoformat()
            )
    return ApiError(status_code, f"provider_{exc.code}", exc.safe_message, details)


def require_library(library_id: int) -> MediaLibrary:
    return require_by_id(
        MediaLibrary,
        library_id,
        "media_library",
        error_message="Media library not found",
        error_details_key="library_id",
    )


def library_import_scope_key(*, library: MediaLibrary) -> str:
    """同库导入/迁移任务按此键 FIFO 排队；执行层保证同键最多一个 running。"""
    return f"library_import:{library.id}"


def storage_provider(
    library: MediaLibrary, *, include_details: bool = True
):
    """获取媒体库绑定的存储提供方，并统一转换未安装与操作错误。"""
    try:
        return MEDIA_PROVIDER_REGISTRY.storage_for(library_handle_for(library))
    except ProviderUnavailableError as exc:
        raise ApiError(
            503,
            "provider_not_installed",
            "媒体提供方未安装",
            {"provider_key": library.provider_key} if include_details else None,
        ) from exc
    except ProviderOperationError as exc:
        raise provider_error(exc, include_details=include_details) from exc


def require_media_provider(provider_key: str):
    try:
        return MEDIA_PROVIDER_REGISTRY.require(provider_key)
    except ProviderUnavailableError as exc:
        raise ApiError(
            503,
            "provider_not_installed",
            "媒体提供方未安装",
            {"provider_key": provider_key},
        ) from exc


def library_handle_for(library: MediaLibrary) -> LibraryHandle:
    return LibraryHandle(
        library_id=library.id,
        provider_key=library.provider_key,
        provider_config=deepcopy(library.provider_config or {}),
        account_key=library.account_key,
    )


def media_handle_for(media: Media) -> MediaHandle:
    return MediaHandle(
        media_id=media.id,
        library=library_handle_for(media.library),
        storage_ref=deepcopy(media.storage_ref or {}),
        file_name=media.file_name,
        file_size_bytes=media.file_size_bytes,
        duration_seconds=media.duration_seconds,
        content_md5=media.content_md5,
        content_sha1=media.content_sha1,
        content_gcid=media.content_gcid,
    )


def mask_secret_provider_config(
    config: dict[str, Any] | None,
    fields: Sequence[ConfigField],
) -> dict[str, Any]:
    """对外响应剥离 secret 类型配置字段。"""
    secret_keys = {field.key for field in fields if field.input == "secret"}
    return {
        key: value
        for key, value in (config or {}).items()
        if key not in secret_keys
    }


def validate_provider_config(
    submitted: object,
    fields: Sequence[ConfigField],
    *,
    error_code: str,
    allow_read_only: bool = False,
) -> dict[str, Any]:
    """校验提交的 provider_config 结构、未知字段和只读字段约束。"""
    if not isinstance(submitted, dict):
        raise ApiError(422, error_code, "provider_config must be an object")
    field_map = {field.key: field for field in fields}
    unknown = sorted(set(submitted) - set(field_map))
    if unknown:
        raise ApiError(
            422,
            error_code,
            "provider_config contains unknown fields",
            {"fields": unknown},
        )
    if not allow_read_only:
        read_only = sorted(key for key in submitted if field_map[key].read_only)
        if read_only:
            raise ApiError(
                422,
                error_code,
                "provider_config contains read-only fields",
                {"fields": read_only},
            )
    return dict(submitted)


def merge_preserved_provider_config(
    submitted: dict[str, Any],
    previous_config: dict[str, Any] | None,
    fields: Sequence[ConfigField],
) -> dict[str, Any]:
    """编辑未提交 secret/read_only 字段时沿用历史配置值。"""
    merged = dict(submitted)
    if not previous_config:
        return merged
    for field in fields:
        if (
            field.key not in merged
            and (field.input == "secret" or field.read_only)
            and field.key in previous_config
        ):
            merged[field.key] = previous_config[field.key]
    return merged


async def dispatch_provider_playback(
    *,
    library: MediaLibrary,
    media: Media,
    delivery: PlaybackDelivery | None,
    build_context: Callable[[PlaybackDelivery], PlaybackContext],
) -> tuple[PlaybackDelivery, Response]:
    """统一解析媒体提供方、校验播放投递方式并调度 handle_playback。"""
    library_handle = library_handle_for(library)
    media_handle = media_handle_for(media)
    try:
        bundle = MEDIA_PROVIDER_REGISTRY.require(library_handle.provider_key)
        effective_delivery: PlaybackDelivery = delivery or bundle.playback_deliveries[0]
        if effective_delivery not in bundle.playback_deliveries:
            raise ApiError(
                422,
                "provider_playback_delivery_unsupported",
                "媒体提供方不支持该播放方式",
            )
        storage = MEDIA_PROVIDER_REGISTRY.storage_for(library_handle)
    except ProviderUnavailableError as exc:
        raise ApiError(503, "provider_not_installed", "媒体提供方未安装") from exc
    except ProviderOperationError as exc:
        raise provider_error(exc, include_details=False) from exc

    context = build_context(effective_delivery)
    try:
        response = await storage.handle_playback(media=media_handle, context=context)
    except ProviderOperationError as exc:
        raise provider_error(exc, include_details=False) from exc
    return effective_delivery, response


def safe_relative_subpath(root: Path, relative_path: str) -> Path | None:
    """将外部提供的相对路径安全解析到 ``root`` 目录内，越界或非法则返回 ``None``。"""
    normalized = (relative_path or "").strip().replace("\\", "/")
    if not normalized or normalized.startswith("/") or "\x00" in normalized:
        return None
    parts = normalized.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    resolved_root = root.resolve()
    candidate = (resolved_root / PurePosixPath(*parts)).resolve()
    if candidate == resolved_root:
        return None
    try:
        candidate.relative_to(resolved_root)
    except ValueError:
        return None
    return candidate


CONTENT_HASH_SPECS: tuple[tuple[str, str, int, bool], ...] = (
    ("md5", "content_md5", 32, False),
    ("sha1", "content_sha1", 40, False),
    ("gcid", "content_gcid", 40, True),
)


def is_valid_hex_hash(value: object, length: int) -> bool:
    return (
        isinstance(value, str)
        and len(value) == length
        and all(ch in "0123456789abcdefABCDEF" for ch in value)
    )


def normalize_content_hashes(
    source: object,
    *,
    allowed_kinds: Collection[str] | None = None,
    strict: bool = False,
) -> dict[str, str]:
    """校验并规范化 ``content_md5``/``content_sha1``/``content_gcid`` 更新字典。"""
    fields: dict[str, str] = {}
    for kind, attr, length, uppercase in CONTENT_HASH_SPECS:
        if allowed_kinds is not None and kind not in allowed_kinds:
            continue
        raw = getattr(source, attr, None)
        if raw is None:
            continue
        if not is_valid_hex_hash(raw, length):
            if strict:
                raise TypeError(f"invalid content hash: {attr}")
            continue
        fields[attr] = raw.upper() if uppercase else raw.lower()
    return fields
