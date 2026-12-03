"""新增每日推荐曝光记录表以及影片导演/厂商索引。"""

name = "20261204_01_add_discovery_exposure_and_creator_indexes"


def migrate(database) -> None:
    database.execute_sql(
        """
        CREATE TABLE IF NOT EXISTS daily_recommendation_exposure (
            id SERIAL PRIMARY KEY,
            snapshot_date DATE NOT NULL,
            movie_id INTEGER NOT NULL REFERENCES movie(id) ON DELETE CASCADE,
            rank INTEGER NOT NULL,
            score DOUBLE PRECISION NOT NULL DEFAULT 0,
            created_at TIMESTAMP NOT NULL
        )
        """
    )
    database.execute_sql(
        "CREATE INDEX IF NOT EXISTS daily_recommendation_exposure_movie_id "
        "ON daily_recommendation_exposure (movie_id)"
    )
    database.execute_sql(
        "CREATE INDEX IF NOT EXISTS daily_recommendation_exposure_snapshot_date "
        "ON daily_recommendation_exposure (snapshot_date)"
    )
    database.execute_sql(
        "CREATE INDEX IF NOT EXISTS daily_recommendation_exposure_movie_id_snapshot_date "
        "ON daily_recommendation_exposure (movie_id, snapshot_date)"
    )
    database.execute_sql(
        "CREATE INDEX IF NOT EXISTS movie_director_name ON movie (director_name)"
    )
    database.execute_sql(
        "CREATE INDEX IF NOT EXISTS movie_maker_name ON movie (maker_name)"
    )
