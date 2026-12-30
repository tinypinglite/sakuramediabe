"""为字幕表补充展示名、来源追踪与内容哈希列。"""

from __future__ import annotations

name = "20261230_02_add_subtitle_source_metadata"


def migrate(database) -> None:
    database.execute_sql(
        "ALTER TABLE subtitle "
        "ADD COLUMN IF NOT EXISTS display_name VARCHAR(255)"
    )
    database.execute_sql(
        "ALTER TABLE subtitle "
        "ADD COLUMN IF NOT EXISTS source_kind VARCHAR(32) NOT NULL DEFAULT 'legacy'"
    )
    database.execute_sql(
        "ALTER TABLE subtitle "
        "ADD COLUMN IF NOT EXISTS source_library_id INTEGER"
    )
    database.execute_sql(
        "ALTER TABLE subtitle "
        "ADD COLUMN IF NOT EXISTS source_key VARCHAR(1024)"
    )
    database.execute_sql(
        "ALTER TABLE subtitle "
        "ADD COLUMN IF NOT EXISTS source_fingerprint VARCHAR(128)"
    )
    database.execute_sql(
        "ALTER TABLE subtitle "
        "ADD COLUMN IF NOT EXISTS content_sha256 VARCHAR(64)"
    )
    database.execute_sql(
        "UPDATE subtitle "
        "SET display_name = NULLIF(regexp_replace(file_path, '^.*[/\\\\]', ''), '') "
        "WHERE display_name IS NULL"
    )
    database.execute_sql(
        "CREATE INDEX IF NOT EXISTS subtitle_movie_id_source_kind_source_library_id "
        "ON subtitle (movie_id, source_kind, source_library_id)"
    )
