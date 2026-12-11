from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import Field

from src.schema.catalog.actors import ImageResource
from src.schema.common.base import SchemaModel


class MediaProviderConfigFieldResource(SchemaModel):
    key: str
    label: str
    input: Literal["text", "secret", "path"]
    required: bool
    description: str | None = None
    multiline: bool = False
    read_only: bool = False
    hint: str | None = None


class MediaProviderLoginCookieCaptureResource(SchemaModel):
    url: str
    capture_names: list[str] = Field(default_factory=list)
    required_names: list[str] = Field(default_factory=list)


class MediaProviderLoginLocalStorageCaptureResource(SchemaModel):
    origin: str
    required_json_keys: list[str] = Field(default_factory=list)


class MediaProviderLibraryLoginResource(SchemaModel):
    mode: Literal["webview"]
    start_url: str
    allowed_hosts: list[str] = Field(default_factory=list)
    cookie_captures: list[MediaProviderLoginCookieCaptureResource] = Field(
        default_factory=list
    )
    local_storage_captures: list[
        MediaProviderLoginLocalStorageCaptureResource
    ] = Field(default_factory=list)
    managed_config_keys: list[str] = Field(default_factory=list)
    timeout_seconds: int


class MediaLibraryProviderResource(SchemaModel):
    provider_key: str
    display_name: str
    library_config_fields: list[MediaProviderConfigFieldResource] = Field(
        default_factory=list
    )
    library_login: MediaProviderLibraryLoginResource | None = None
    playback_deliveries: list[Literal["proxy", "redirect"]] = Field(
        default_factory=list
    )
    download_config_fields: list[MediaProviderConfigFieldResource] | None
    # v21 扩展字段：让既有 /media-libraries/providers 接口同样能感知拆层与外部扫描能力。
    connection_config_fields: list[MediaProviderConfigFieldResource] = Field(
        default_factory=list
    )
    managed_library_config_fields: list[MediaProviderConfigFieldResource] = Field(
        default_factory=list
    )
    supports_external_scan: bool = False
    supports_external_scan_sidecars: bool = False
    external_scan_config_fields: list[MediaProviderConfigFieldResource] = Field(
        default_factory=list
    )


class MediaLibraryResource(SchemaModel):
    id: int
    name: str
    connection_id: int
    connection_name: str = ""
    provider_key: str
    library_mode: Literal["managed", "external_scan"] = "managed"
    content_kind: Literal["jav", "video"] | None = None
    library_config: dict[str, Any] = Field(default_factory=dict)
    # 兼容字段：返回脱敏后的有效配置视图（托管旧客户端/既有测试兼容）。
    provider_config: dict[str, Any] = Field(default_factory=dict)
    account_key: str | None = None
    scan_settings: dict[str, Any] = Field(default_factory=dict)
    default_view_mode: str = "auto"
    last_scan_at: datetime | None = None
    last_scan_summary: dict[str, Any] | None = None
    is_scanning: bool = False
    active_scan_task_run_id: int | None = None
    supports_in_place_import: bool = False
    # 当 include_stats=True 或单库详情时填充。
    item_count: int | None = None
    valid_media_count: int | None = None
    invalid_media_count: int | None = None
    unmatched_count: int | None = None
    preview_covers: list[ImageResource] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_model(cls, library) -> "MediaLibraryResource":
        connection = library.connection
        return cls.model_validate(
            {
                "id": library.id,
                "name": library.name,
                "connection_id": library.connection_id,
                "connection_name": connection.name if connection is not None else "",
                "provider_key": library.provider_key,
                "library_mode": library.library_mode,
                "content_kind": library.content_kind,
                "library_config": dict(library.library_config or {}),
                "provider_config": dict(library.library_config or {}),
                "account_key": connection.account_key if connection is not None else None,
                "scan_settings": dict(library.scan_settings or {}),
                "default_view_mode": library.default_view_mode or "auto",
                "last_scan_at": library.last_scan_at,
                "last_scan_summary": (
                    dict(library.last_scan_summary)
                    if isinstance(library.last_scan_summary, dict)
                    else None
                ),
                "created_at": library.created_at,
                "updated_at": library.updated_at,
            }
        )


class MediaLibraryCreateRequest(SchemaModel):
    name: str
    # 新 v21 入口：指定 connection_id + library_mode + content_kind + library_config。
    connection_id: int | None = Field(default=None, gt=0)
    library_mode: Literal["managed", "external_scan"] = "managed"
    content_kind: Literal["jav", "video"] | None = None
    library_config: dict[str, Any] | None = None
    scan_settings: dict[str, Any] | None = None
    default_view_mode: Literal[
        "auto", "poster_wall", "folder_collection", "folder_tree", "flat"
    ] = "auto"
    # 兼容旧入口：未传 connection_id 时按 provider_key + provider_config + auth_session_id 创建托管库。
    provider_key: str | None = None
    provider_config: dict[str, Any] | None = None
    auth_session_id: str | None = None


class MediaLibraryUpdateRequest(SchemaModel):
    name: str | None = None
    connection_id: int | None = None
    library_mode: Literal["managed", "external_scan"] | None = None
    content_kind: Literal["jav", "video"] | None = None
    library_config: dict[str, Any] | None = None
    scan_settings: dict[str, Any] | None = None
    default_view_mode: Literal[
        "auto", "poster_wall", "folder_collection", "folder_tree", "flat"
    ] | None = None
    # 兼容旧入口
    provider_config: dict[str, Any] | None = None
    auth_session_id: str | None = None


class MediaLibraryScanTriggerRequest(SchemaModel):
    allow_empty_root: bool = False


class MediaLibraryScanAcceptedResponse(SchemaModel):
    task_run_id: int
    task_key: str
    state: str


class MediaLibraryLoginCookieSet(SchemaModel):
    url: str
    values: dict[str, str] = Field(default_factory=dict)


class MediaLibraryLoginLocalStorageSet(SchemaModel):
    origin: str
    items: dict[str, str] = Field(default_factory=dict)


class MediaLibraryProviderLoginSessionCreateRequest(SchemaModel):
    provider_key: str
    cookies: list[MediaLibraryLoginCookieSet] = Field(default_factory=list)
    local_storage: list[MediaLibraryLoginLocalStorageSet] = Field(default_factory=list)


class MediaLibraryProviderLoginSessionResource(SchemaModel):
    id: str
    provider_key: str
    account_label: str | None
    expires_at: datetime
