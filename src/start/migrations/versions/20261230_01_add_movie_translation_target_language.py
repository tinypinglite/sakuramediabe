"""新增内置影片翻译目标语言配置列。"""

from __future__ import annotations

name = "20261230_01_add_movie_translation_target_language"


def migrate(database) -> None:
    database.execute_sql(
        "ALTER TABLE movie_translation_settings "
        "ADD COLUMN IF NOT EXISTS target_language VARCHAR(16) NOT NULL DEFAULT 'zh-CN'"
    )
