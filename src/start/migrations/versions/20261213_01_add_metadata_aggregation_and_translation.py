"""新增元数据源字段优先配置、影片翻译状态与内置翻译设置表。"""

name = "20261213_01_add_metadata_aggregation_and_translation"


def migrate(database) -> None:
    database.execute_sql(
        """
        CREATE TABLE IF NOT EXISTS metadata_source_settings (
            id SERIAL PRIMARY KEY,
            field_priorities JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at TIMESTAMP NOT NULL,
            updated_at TIMESTAMP NOT NULL,
            CONSTRAINT metadata_source_settings_singleton CHECK (id = 1)
        )
        """
    )
    database.execute_sql(
        """
        INSERT INTO metadata_source_settings (
            id, field_priorities, created_at, updated_at
        ) VALUES (
            1, '{}'::jsonb, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
        )
        ON CONFLICT (id) DO NOTHING
        """
    )

    database.execute_sql(
        """
        CREATE TABLE IF NOT EXISTS movie_translation (
            movie_id INTEGER PRIMARY KEY REFERENCES movie(id) ON DELETE CASCADE,
            raw_title TEXT NOT NULL DEFAULT '',
            raw_summary TEXT NOT NULL DEFAULT '',
            title_status VARCHAR(16) NOT NULL DEFAULT 'pending',
            summary_status VARCHAR(16) NOT NULL DEFAULT 'pending',
            title_attempts INTEGER NOT NULL DEFAULT 0,
            summary_attempts INTEGER NOT NULL DEFAULT 0,
            title_error TEXT NOT NULL DEFAULT '',
            summary_error TEXT NOT NULL DEFAULT '',
            summary_backfill_status VARCHAR(16) NOT NULL DEFAULT 'pending',
            summary_backfill_attempts INTEGER NOT NULL DEFAULT 0,
            summary_backfill_error TEXT NOT NULL DEFAULT '',
            translated_at TIMESTAMP NULL,
            created_at TIMESTAMP NOT NULL,
            updated_at TIMESTAMP NOT NULL
        )
        """
    )
    database.execute_sql(
        """
        CREATE INDEX IF NOT EXISTS movie_translation_pending_idx
            ON movie_translation (movie_id)
            WHERE title_status IN ('pending', 'failed')
               OR summary_status IN ('pending', 'failed')
        """
    )
    database.execute_sql(
        """
        CREATE INDEX IF NOT EXISTS movie_translation_backfill_pending_idx
            ON movie_translation (movie_id)
            WHERE summary_backfill_status IN ('pending', 'failed')
        """
    )

    database.execute_sql(
        """
        CREATE TABLE IF NOT EXISTS movie_translation_settings (
            id SERIAL PRIMARY KEY,
            enabled BOOLEAN NOT NULL DEFAULT FALSE,
            api_key VARCHAR(512) NOT NULL DEFAULT '',
            base_url VARCHAR(1024) NOT NULL DEFAULT 'https://api.deepseek.com',
            model VARCHAR(255) NOT NULL DEFAULT 'deepseek-flash',
            api_type VARCHAR(32) NOT NULL DEFAULT 'chat_completions',
            reasoning_effort VARCHAR(16) NOT NULL DEFAULT 'none',
            timeout_seconds DOUBLE PRECISION NOT NULL DEFAULT 60.0,
            min_release_year INTEGER NULL DEFAULT 2015,
            created_at TIMESTAMP NOT NULL,
            updated_at TIMESTAMP NOT NULL,
            CONSTRAINT movie_translation_settings_singleton CHECK (id = 1)
        )
        """
    )
    database.execute_sql(
        """
        INSERT INTO movie_translation_settings (
            id,
            enabled,
            api_key,
            base_url,
            model,
            api_type,
            reasoning_effort,
            timeout_seconds,
            min_release_year,
            created_at,
            updated_at
        ) VALUES (
            1,
            FALSE,
            '',
            'https://api.deepseek.com',
            'deepseek-flash',
            'chat_completions',
            'none',
            60.0,
            2015,
            CURRENT_TIMESTAMP,
            CURRENT_TIMESTAMP
        )
        ON CONFLICT (id) DO NOTHING
        """
    )
