"""图搜待索引队列改部分索引并移除 movie.stats_updated_at 单列索引以支持 HOT 更新。"""

from __future__ import annotations

name = "20261210_01_optimize_write_amplification_indexes"


def migrate(database) -> None:
    database.execute_sql(
        "DROP INDEX IF EXISTS mediathumbnail_image_search_index_status_id"
    )
    database.execute_sql(
        "CREATE INDEX IF NOT EXISTS mediathumbnail_image_search_index_status_id "
        "ON media_thumbnail (image_search_index_status, id) "
        "WHERE image_search_index_status IN (0, 1)"
    )
    database.execute_sql(
        "DROP INDEX IF EXISTS movieplotimage_image_search_index_status_id"
    )
    database.execute_sql(
        "CREATE INDEX IF NOT EXISTS movieplotimage_image_search_index_status_id "
        "ON movie_plot_image (image_search_index_status, id) "
        "WHERE image_search_index_status IN (0, 1)"
    )
    database.execute_sql(
        "DROP INDEX IF EXISTS movie_cover_image_search_index_status_id"
    )
    database.execute_sql(
        "CREATE INDEX IF NOT EXISTS movie_cover_image_search_index_status_id "
        "ON movie (cover_image_search_index_status, id) "
        "WHERE cover_image_id IS NOT NULL AND cover_image_search_index_status IN (0, 1)"
    )
    database.execute_sql("DROP INDEX IF EXISTS movie_stats_updated_at")
