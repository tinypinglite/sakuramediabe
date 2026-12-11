from __future__ import annotations

from typing import Any
from uuid import uuid4

import peewee
from peewee import SQL

from src.model.base import BaseModel, JsonTextField
from src.model.mixins import TimestampedMixin

LIBRARY_MODE_MANAGED = "managed"
LIBRARY_MODE_EXTERNAL_SCAN = "external_scan"
VALID_LIBRARY_MODES = frozenset({LIBRARY_MODE_MANAGED, LIBRARY_MODE_EXTERNAL_SCAN})

LIBRARY_CONTENT_KIND_JAV = "jav"
LIBRARY_CONTENT_KIND_VIDEO = "video"
VALID_LIBRARY_CONTENT_KINDS = frozenset(
    {LIBRARY_CONTENT_KIND_JAV, LIBRARY_CONTENT_KIND_VIDEO}
)

LIBRARY_VIEW_MODE_AUTO = "auto"
LIBRARY_VIEW_MODE_POSTER_WALL = "poster_wall"
LIBRARY_VIEW_MODE_FOLDER_COLLECTION = "folder_collection"
LIBRARY_VIEW_MODE_FOLDER_TREE = "folder_tree"
LIBRARY_VIEW_MODE_FLAT = "flat"
VALID_LIBRARY_VIEW_MODES = frozenset(
    {
        LIBRARY_VIEW_MODE_AUTO,
        LIBRARY_VIEW_MODE_POSTER_WALL,
        LIBRARY_VIEW_MODE_FOLDER_COLLECTION,
        LIBRARY_VIEW_MODE_FOLDER_TREE,
        LIBRARY_VIEW_MODE_FLAT,
    }
)


class StorageConnection(TimestampedMixin, BaseModel):
    """存储连接（账号凭据、限流归属与容量统计的唯一真相源）。"""

    name = peewee.CharField(max_length=255, unique=True, index=True)
    provider_key = peewee.CharField(max_length=255, index=True)
    connection_config = JsonTextField(default=dict)
    account_key = peewee.CharField(max_length=255, null=True)

    class Meta:
        table_name = "storage_connection"


# 同一网盘账号只允许建立一个存储连接，避免 115 / 光鸭多连接互相踢会话。
StorageConnection.add_index(
    peewee.ModelIndex(
        StorageConnection,
        (StorageConnection.provider_key, StorageConnection.account_key),
        unique=True,
        name="storage_connection_provider_account_unique",
        where=StorageConnection.account_key.is_null(False)
        & (StorageConnection.account_key != ""),
    )
)


def _allocate_connection_name(base: str) -> str:
    candidate = base[:255]
    if not StorageConnection.select().where(StorageConnection.name == candidate).exists():
        return candidate
    suffix = f"-{uuid4().hex[:8]}"
    return f"{base[: 255 - len(suffix)]}{suffix}"


def _resolve_or_create_connection(
    *,
    library_name: str,
    provider_key: str,
    account_key: str | None,
) -> StorageConnection:
    normalized_account = (account_key or "").strip() or None
    if normalized_account is not None:
        existing = StorageConnection.get_or_none(
            StorageConnection.provider_key == provider_key,
            StorageConnection.account_key == normalized_account,
        )
        if existing is not None:
            return existing
    conn_name = _allocate_connection_name(f"{library_name} ({provider_key})")
    return StorageConnection.create(
        name=conn_name,
        provider_key=provider_key,
        connection_config={},
        account_key=normalized_account,
    )


class MediaLibrary(TimestampedMixin, BaseModel):
    name = peewee.CharField(max_length=255, unique=True, index=True)
    connection = peewee.ForeignKeyField(
        StorageConnection,
        backref="libraries",
        on_delete="RESTRICT",
        column_name="connection_id",
    )
    # 不可变冗余镜像：与 connection.provider_key 保持一致，避免统计/筛选查询反复 JOIN。
    provider_key = peewee.CharField(max_length=255, index=True)
    library_mode = peewee.CharField(
        max_length=32,
        default=LIBRARY_MODE_MANAGED,
        constraints=[SQL("DEFAULT 'managed'")],
    )
    content_kind = peewee.CharField(max_length=32, null=True)
    library_config = JsonTextField(default=dict)
    scan_settings = JsonTextField(default=dict)
    default_view_mode = peewee.CharField(
        max_length=32,
        default=LIBRARY_VIEW_MODE_AUTO,
        constraints=[SQL("DEFAULT 'auto'")],
    )
    last_scan_at = peewee.DateTimeField(null=True)
    last_scan_summary = JsonTextField(null=True, default=None)

    @property
    def account_key(self) -> str | None:
        return self.connection.account_key if self.connection_id is not None else None

    @property
    def effective_provider_config(self) -> dict[str, Any]:
        conn_cfg = (
            dict(self.connection.connection_config or {})
            if self.connection_id is not None
            else {}
        )
        lib_cfg = dict(self.library_config or {})
        return {**conn_cfg, **lib_cfg}

    @property
    def provider_config(self) -> dict[str, Any]:
        """兼容只读视图：合并连接配置与库配置（凭据仅存于 StorageConnection）。"""
        return self.effective_provider_config

    @provider_config.setter
    def provider_config(self, value: dict[str, Any]) -> None:
        self.library_config = dict(value or {})

    @classmethod
    def create(cls, **query):
        # 兼容旧测试与内部夹具按 (provider_key, provider_config, account_key) 简写建库。
        legacy_provider_config = query.pop("provider_config", None)
        legacy_account_key = query.pop("account_key", None)
        if legacy_provider_config is not None and "library_config" not in query:
            query["library_config"] = dict(legacy_provider_config)
        connection = query.get("connection")
        if connection is None and query.get("connection_id") is None:
            provider_key = str(query.get("provider_key") or "").strip()
            library_name = str(query.get("name") or "library").strip() or "library"
            connection = _resolve_or_create_connection(
                library_name=library_name,
                provider_key=provider_key,
                account_key=legacy_account_key,
            )
            query["connection"] = connection
        elif connection is not None and not query.get("provider_key"):
            query["provider_key"] = connection.provider_key
        elif query.get("connection_id") is not None and not query.get("provider_key"):
            conn_row = StorageConnection.get_by_id(query["connection_id"])
            query["provider_key"] = conn_row.provider_key
        return super().create(**query)

    def save(self, *args, **kwargs):
        if self.connection_id is not None and not self.provider_key:
            self.provider_key = self.connection.provider_key
        if self.library_mode == LIBRARY_MODE_MANAGED:
            if self.content_kind is not None:
                raise ValueError("managed media library must have content_kind=None")
        elif self.library_mode == LIBRARY_MODE_EXTERNAL_SCAN:
            if self.content_kind not in VALID_LIBRARY_CONTENT_KINDS:
                raise ValueError(
                    "external_scan media library requires content_kind in ('jav', 'video')"
                )
        else:
            raise ValueError(f"invalid library_mode: {self.library_mode!r}")
        return super().save(*args, **kwargs)

    class Meta:
        table_name = "media_library"
        indexes = ((("library_mode", "content_kind"), False),)
        constraints = [
            SQL(
                "CONSTRAINT media_library_mode_content_kind_check CHECK ("
                "(library_mode = 'managed' AND content_kind IS NULL) OR "
                "(library_mode = 'external_scan' AND content_kind IN ('jav', 'video'))"
                ")"
            )
        ]
