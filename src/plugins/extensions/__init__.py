"""宿主扩展点目录：key -> 领域校验器。

核心机制（loader）只做通用结构校验；本目录登记宿主支持的扩展点，
并把 data 的领域解释委托给对应领域模块。新增业务扩展点时在这里注册，
机制本身不需要改动。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from src.plugins.extensions.media_provider import (
    MEDIA_PROVIDER_EXTENSION_KEY,
    validate_media_provider_extension,
)
from src.plugins.extensions.metadata import (
    METADATA_SOURCE_EXTENSION_KEY,
    validate_metadata_extension,
)
from src.plugins.extensions.ranking import (
    RANKING_SOURCE_EXTENSION_KEY,
    validate_ranking_extension,
)
from src.plugins.extensions.reviews import (
    REVIEWS_EXTENSION_KEY,
    validate_reviews_extension,
)
from src.plugins.extensions.stats import (
    STATS_SOURCE_EXTENSION_KEY,
    validate_stats_extension,
)

# key -> validator(plugin_id, extension)；未登记的 key 会被 loader 拒绝。
EXTENSION_VALIDATORS: dict[str, Callable[..., Any]] = {
    METADATA_SOURCE_EXTENSION_KEY: validate_metadata_extension,
    REVIEWS_EXTENSION_KEY: validate_reviews_extension,
    STATS_SOURCE_EXTENSION_KEY: validate_stats_extension,
    RANKING_SOURCE_EXTENSION_KEY: validate_ranking_extension,
    MEDIA_PROVIDER_EXTENSION_KEY: validate_media_provider_extension,
}

# 允许同一插件重复声明的扩展点；未列出的 key 仍要求插件内部唯一。
REPEATABLE_EXTENSION_KEYS: frozenset[str] = frozenset(
    {RANKING_SOURCE_EXTENSION_KEY}
)


def collect_extension_sources(
    registrations,
    extension_key: str,
    validator: Callable[..., Any],
) -> tuple[tuple[str, str, dict[str, str] | None, Any], ...]:
    """从插件注册表中提取并校验指定扩展点，返回 ``(plugin_id, display_name, display_name_i18n, source)`` 元组。"""
    return tuple(
        (
            registration.plugin_id,
            registration.display_name,
            registration.display_name_i18n,
            validator(plugin_id=registration.plugin_id, extension=extension),
        )
        for registration in registrations
        for extension in registration.extensions
        if extension.key == extension_key
    )


def filter_enabled_sources(
    sources: Sequence[tuple[str, str, dict[str, str] | None, Any]],
    enabled_plugin_ids: Sequence[str],
) -> tuple[tuple[str, str, dict[str, str] | None, Any], ...]:
    """按宿主启用列表顺序筛选已注册的扩展来源。"""
    by_id = {
        plugin_id: (name, name_i18n, source)
        for plugin_id, name, name_i18n, source in sources
    }
    return tuple(
        (plugin_id, *by_id[plugin_id])
        for plugin_id in enabled_plugin_ids
        if plugin_id in by_id
    )
