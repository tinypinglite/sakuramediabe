"""元数据源字段优先配置服务（DB 单例表，API/APS 实时生效）。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from peewee import DatabaseError, IntegrityError

from src.common.errors import ApiError
from src.common.runtime_time import utc_now_for_db
from src.model import MetadataSourceSettings, get_database
from src.plugins.extensions.metadata import (
    METADATA_FIELD_GROUPS,
    MetadataFieldGroup,
    metadata_source_supports_group,
)


def _empty_priorities() -> dict[MetadataFieldGroup, list[str]]:
    return {group: [] for group in METADATA_FIELD_GROUPS}


def _normalize_stored_priorities(
    raw: object,
) -> dict[MetadataFieldGroup, list[str]]:
    result = _empty_priorities()
    if not isinstance(raw, Mapping):
        return result
    for group in METADATA_FIELD_GROUPS:
        items = raw.get(group)
        if not isinstance(items, list):
            continue
        cleaned: list[str] = []
        seen: set[str] = set()
        for item in items:
            if not isinstance(item, str):
                continue
            plugin_id = item.strip()
            if not plugin_id or plugin_id in seen:
                continue
            seen.add(plugin_id)
            cleaned.append(plugin_id)
        result[group] = cleaned
    return result


def seed_default_metadata_source_settings(database=None) -> None:
    """初始化默认元数据源字段优先配置单例（id = 1）。"""
    db = database or get_database()
    with db.atomic():
        if (
            MetadataSourceSettings.select(MetadataSourceSettings.id)
            .where(MetadataSourceSettings.id == 1)
            .exists()
        ):
            return
        now = utc_now_for_db()
        try:
            MetadataSourceSettings.create(
                id=1,
                field_priorities={},
                created_at=now,
                updated_at=now,
            )
        except IntegrityError:
            pass


def _get_or_create_row(*, for_update: bool = False) -> MetadataSourceSettings:
    query = MetadataSourceSettings.select().where(MetadataSourceSettings.id == 1)
    if for_update:
        query = query.for_update()
    row = query.get_or_none()
    if row is not None:
        return row
    now = utc_now_for_db()
    try:
        return MetadataSourceSettings.create(
            id=1,
            field_priorities={},
            created_at=now,
            updated_at=now,
        )
    except IntegrityError:
        retry = MetadataSourceSettings.select().where(MetadataSourceSettings.id == 1)
        if for_update:
            retry = retry.for_update()
        return retry.get()


def get_field_priorities() -> dict[MetadataFieldGroup, list[str]]:
    """读取各字段槽位的优先元数据源配置；DB 未就绪（如纯单测）时返回空配置。"""
    try:
        db = get_database()
    except RuntimeError:
        return _empty_priorities()
    if db.is_closed():
        return _empty_priorities()
    try:
        row = MetadataSourceSettings.get_or_none(MetadataSourceSettings.id == 1)
    except DatabaseError:
        return _empty_priorities()
    if row is None:
        return _empty_priorities()
    return _normalize_stored_priorities(row.field_priorities)


def update_field_priorities(
    field_priorities: Mapping[str, Sequence[str]],
) -> dict[MetadataFieldGroup, list[str]]:
    """校验并保存 6 槽位字段优先源配置；修改后 API 与 APS 实时生效。"""
    from src.service.catalog.plugin_sources import MetadataSourceService

    unknown_groups = set(field_priorities) - set(METADATA_FIELD_GROUPS)
    if unknown_groups:
        raise ApiError(
            422,
            "invalid_metadata_field_priorities",
            f"未知的元数据字段槽位: {', '.join(sorted(unknown_groups))}",
            {"groups": sorted(unknown_groups)},
        )

    enabled_map = {
        plugin_id: source
        for plugin_id, _name, _name_i18n, source in (
            MetadataSourceService.enabled_plugin_sources()
        )
    }

    normalized = _empty_priorities()
    for group in METADATA_FIELD_GROUPS:
        raw_ids = field_priorities.get(group, ())
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw_id in raw_ids:
            plugin_id = (raw_id or "").strip()
            if not plugin_id:
                continue
            if plugin_id in seen:
                raise ApiError(
                    422,
                    "invalid_metadata_field_priorities",
                    f"字段槽位 {group} 包含重复元数据源: {plugin_id}",
                    {"group": group, "plugin_id": plugin_id},
                )
            source = enabled_map.get(plugin_id)
            if source is None:
                raise ApiError(
                    422,
                    "invalid_metadata_field_priorities",
                    f"元数据源未启用或不存在: {plugin_id}",
                    {"group": group, "plugin_id": plugin_id},
                )
            if not metadata_source_supports_group(source, group):
                raise ApiError(
                    422,
                    "invalid_metadata_field_priorities",
                    f"元数据源 {plugin_id} 不提供字段槽位 {group}",
                    {"group": group, "plugin_id": plugin_id},
                )
            seen.add(plugin_id)
            cleaned.append(plugin_id)
        normalized[group] = cleaned

    persisted = {group: ids for group, ids in normalized.items() if ids}
    with get_database().atomic():
        row = _get_or_create_row(for_update=True)
        row.field_priorities = persisted
        row.save(only=[MetadataSourceSettings.field_priorities])
    return normalized
