"""新增影片封面剧照与正片画面的视觉吸引力分字段及排序索引。"""

from __future__ import annotations

name = "20261204_03_add_movie_visual_appeal_scores"


def migrate(database) -> None:
    database.execute_sql(
        """
        ALTER TABLE movie
            ADD COLUMN IF NOT EXISTS cover_appeal_score DOUBLE PRECISION NULL,
            ADD COLUMN IF NOT EXISTS cover_appeal_version VARCHAR(64) NULL,
            ADD COLUMN IF NOT EXISTS media_appeal_score DOUBLE PRECISION NULL,
            ADD COLUMN IF NOT EXISTS media_appeal_version VARCHAR(64) NULL
        """
    )
    database.execute_sql(
        "CREATE INDEX IF NOT EXISTS movie_cover_appeal_score_sort "
        "ON movie (cover_appeal_score DESC NULLS LAST, id DESC NULLS LAST)"
    )
    database.execute_sql(
        "CREATE INDEX IF NOT EXISTS movie_media_appeal_score_sort "
        "ON movie (media_appeal_score DESC NULLS LAST, id DESC NULLS LAST)"
    )
