from collections.abc import Sequence
from copy import deepcopy
from typing import Any

from src.api.exception.errors import ApiError
from src.model import Media, MediaLibrary
from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_REGISTRY,
    ConfigField,
    LibraryHandle,
    MediaHandle,
    ProviderOperationError,
    ProviderUnavailableError,
)

PROVIDER_ERROR_STATUS_CODES: dict[str, int] = {
    "invalid_config": 422,
    "authentication_failed": 401,
    "source_not_found": 404,
    "task_not_managed": 409,
    "source_blacklisted": 422,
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
    details = (
        {"provider_key": exc.provider_key, "operation": operation or exc.operation}
        if include_details
        else None
    )
    return ApiError(status_code, f"provider_{exc.code}", exc.safe_message, details)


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
        content_md5=getattr(media, "content_md5", None),
        content_sha1=getattr(media, "content_sha1", None),
        content_gcid=getattr(media, "content_gcid", None),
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
