"""将旧翻译插件配置一次性迁入内置翻译设置并停用旧插件。"""

from src.service.catalog.movie_translation_settings_service import (
    migrate_legacy_translate_plugin_settings,
)

name = "20261213_02_migrate_legacy_translation_plugin_settings"


def migrate(database) -> None:
    migrate_legacy_translate_plugin_settings(database)
