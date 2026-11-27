"""向后兼容转发：闭源插件从本路径导入 MovieStatsSourceService。"""

from src.service.catalog.plugin_sources import (
    LEGACY_HEAT_VERSION,
    LEGACY_STATS_SOURCE,
    MovieStatsSourceService,
    MovieStatsSourceUnavailable,
)

__all__ = [
    "LEGACY_HEAT_VERSION",
    "LEGACY_STATS_SOURCE",
    "MovieStatsSourceService",
    "MovieStatsSourceUnavailable",
]
