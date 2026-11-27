"""互动数来源注册表与单插件绑定。"""

from __future__ import annotations

from src.config.config import settings
from src.i18n import SUPPORTED_LANGUAGES, translate
from src.plugins.extensions import collect_extension_sources, filter_enabled_sources
from src.plugins.extensions.stats import (
    STATS_SOURCE_EXTENSION_KEY,
    PluginMovieStatsField,
    PluginMovieStatsSource,
    validate_stats_extension,
)

LEGACY_STATS_SOURCE = "legacy:host"
LEGACY_HEAT_VERSION = "host:v6"

_LEGACY_FIELD_SPECS = (
    ("score", "float", "stats.fields.score", None),
    ("score_number", "int", "stats.fields.score_number", None),
    ("watched_count", "int", "stats.fields.watched_count", None),
    ("want_watch_count", "int", "stats.fields.want_watch_count", None),
    ("comment_count", "int", "stats.fields.comment_count", None),
)


class MovieStatsSourceUnavailable(RuntimeError):
    pass


class MovieStatsSourceService:
    sources = ()

    @classmethod
    def register(cls, registrations):
        cls.sources = collect_extension_sources(
            registrations, STATS_SOURCE_EXTENSION_KEY, validate_stats_extension
        )

    @classmethod
    def enabled_sources(cls):
        return filter_enabled_sources(cls.sources, settings.plugins.enabled)

    @classmethod
    def _bound_entry(cls):
        plugin_id = settings.plugins.stats_source
        if not plugin_id:
            raise MovieStatsSourceUnavailable("未绑定互动数来源")
        entry = next(
            (item for item in cls.enabled_sources() if item[0] == plugin_id),
            None,
        )
        if entry is None:
            raise MovieStatsSourceUnavailable(
                f"绑定的互动数来源不可用: {plugin_id}"
            )
        return entry

    @classmethod
    def bound_source(cls) -> tuple[str, PluginMovieStatsSource]:
        plugin_id, _name, _name_i18n, source = cls._bound_entry()
        return plugin_id, source

    @classmethod
    def describe_bound_source(cls) -> dict | None:
        try:
            plugin_id, name, name_i18n, source = cls._bound_entry()
        except MovieStatsSourceUnavailable:
            return None
        return {
            "plugin_id": plugin_id,
            "display_name": name,
            "display_name_i18n": name_i18n,
            "heat_version": source.heat_version,
            "fields": source.fields,
        }

    @classmethod
    def legacy_fields(cls) -> list[PluginMovieStatsField]:
        return [
            PluginMovieStatsField(
                key=key,
                value_type=value_type,
                label_i18n={
                    locale: translate(label_key, locale=locale)
                    for locale in SUPPORTED_LANGUAGES
                },
                max=max_value,
            )
            for key, value_type, label_key, max_value in _LEGACY_FIELD_SPECS
        ]

