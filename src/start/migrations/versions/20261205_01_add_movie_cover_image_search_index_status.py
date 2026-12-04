"""新增影片封面图搜索引状态列及待处理队列部分索引。"""

from __future__ import annotations

name = "20261205_01_add_movie_cover_image_search_index_status"


def migrate(database) -> None:
    database.execute_sql(
        "ALTER TABLE movie "
        "ADD COLUMN IF NOT EXISTS cover_image_search_index_status INTEGER NOT NULL DEFAULT 0"
    )
    database.execute_sql(
        "CREATE INDEX IF NOT EXISTS movie_cover_image_search_index_status_id "
        "ON movie (cover_image_search_index_status, id) "
        "WHERE cover_image_id IS NOT NULL"
    )
