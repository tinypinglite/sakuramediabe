"""存储连接（StorageConnection）请求与响应 Schema。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import Field

from src.schema.common.base import SchemaModel
from src.schema.playback.media_libraries import (
    MediaProviderConfigFieldResource,
    MediaProviderLibraryLoginResource,
)
from src.schema.transfers.media_import import ImportBrowseEntryResource


class StorageConnectionSpaceUsageResource(SchemaModel):
    total_bytes: int | None = None
    used_bytes: int | None = None
    free_bytes: int | None = None


class StorageProviderCatalogResource(SchemaModel):
    provider_key: str
    display_name: str
    connection_config_fields: list[MediaProviderConfigFieldResource] = Field(
        default_factory=list
    )
    connection_login: MediaProviderLibraryLoginResource | None = None
    managed_library_config_fields: list[MediaProviderConfigFieldResource] = Field(
        default_factory=list
    )
    supports_external_scan: bool = False
    supports_external_scan_sidecars: bool = False
    external_scan_config_fields: list[MediaProviderConfigFieldResource] = Field(
        default_factory=list
    )
    supports_connection_browse: bool = False
    playback_deliveries: list[Literal["proxy", "redirect"]] = Field(default_factory=list)
    download_config_fields: list[MediaProviderConfigFieldResource] | None = None


class StorageConnectionResource(SchemaModel):
    id: int
    name: str
    provider_key: str
    provider_display_name: str | None = None
    connection_config: dict[str, Any] = Field(default_factory=dict)
    account_key: str | None = None
    library_count: int = 0
    supports_external_scan: bool = False
    supports_external_scan_sidecars: bool = False
    supports_connection_browse: bool = False
    space_usage: StorageConnectionSpaceUsageResource | None = None
    created_at: datetime
    updated_at: datetime


class StorageConnectionCreateRequest(SchemaModel):
    name: str
    provider_key: str
    connection_config: dict[str, Any] = Field(default_factory=dict)
    auth_session_id: str | None = None


class StorageConnectionUpdateRequest(SchemaModel):
    name: str | None = None
    connection_config: dict[str, Any] | None = None
    auth_session_id: str | None = None


class StorageConnectionBrowseRequest(SchemaModel):
    parent_ref: dict[str, Any] | None = None
    cursor: str | None = None
    limit: int = Field(default=50, ge=1, le=200)


class StorageConnectionBrowseResponse(SchemaModel):
    connection_id: int
    entries: list[ImportBrowseEntryResource] = Field(default_factory=list)
    next_cursor: str | None = None


class StorageConnectionDiagnosticCheckResource(SchemaModel):
    key: str
    status: Literal["ok", "warning", "failed", "skipped"]
    code: str
    message: str
    details: dict[str, Any] | None = None


class StorageConnectionTestResponse(SchemaModel):
    status: Literal["ok", "warning", "failed"]
    checks: list[StorageConnectionDiagnosticCheckResource] = Field(default_factory=list)
