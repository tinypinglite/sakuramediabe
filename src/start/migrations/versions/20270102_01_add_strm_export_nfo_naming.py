"""新增 STRM 导出 NFO 文件命名方式配置列。"""

from __future__ import annotations

name = "20270102_01_add_strm_export_nfo_naming"


def migrate(database) -> None:
    database.execute_sql(
        "ALTER TABLE strm_export_settings "
        "ADD COLUMN IF NOT EXISTS nfo_naming VARCHAR(32) NOT NULL DEFAULT 'movie_nfo'"
    )
