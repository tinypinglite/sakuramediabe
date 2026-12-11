"""为 media 补充外部扫描/未匹配字段并新增 library_folder_meta 目录展示元数据表。"""

from __future__ import annotations

name = "20261212_02_add_external_scan_and_unmatched"


def _has_constraint(database, table: str, constraint_name: str) -> bool:
    cursor = database.execute_sql(
        """
        SELECT 1
        FROM information_schema.table_constraints
        WHERE table_schema = current_schema()
          AND table_name = %s
          AND constraint_name = %s
        LIMIT 1
        """,
        (table, constraint_name),
    )
    return cursor.fetchone() is not None


def migrate(database) -> None:
    database.execute_sql(
        """
        ALTER TABLE media
            ADD COLUMN IF NOT EXISTS scan_root_key VARCHAR(255) NULL,
            ADD COLUMN IF NOT EXISTS relative_path VARCHAR(2048) NULL,
            ADD COLUMN IF NOT EXISTS folder_path VARCHAR(2048) NULL,
            ADD COLUMN IF NOT EXISTS external_file_id VARCHAR(512) NULL,
            ADD COLUMN IF NOT EXISTS match_status VARCHAR(32) NOT NULL DEFAULT 'matched',
            ADD COLUMN IF NOT EXISTS match_error_reason VARCHAR(64) NULL,
            ADD COLUMN IF NOT EXISTS match_error_detail TEXT NULL,
            ADD COLUMN IF NOT EXISTS parsed_movie_number VARCHAR(255) NULL,
            ADD COLUMN IF NOT EXISTS nfo_fingerprint VARCHAR(128) NULL,
            ADD COLUMN IF NOT EXISTS preview_image_id INTEGER NULL
                REFERENCES image(id) ON DELETE SET NULL
        """
    )

    if not _has_constraint(database, "media", "media_owner_match_status_check"):
        database.execute_sql(
            """
            ALTER TABLE media
                ADD CONSTRAINT media_owner_match_status_check
                CHECK (
                    NOT (movie_number IS NOT NULL AND video_item_id IS NOT NULL)
                    AND (
                        (match_status = 'matched' AND (movie_number IS NOT NULL OR video_item_id IS NOT NULL))
                        OR
                        (match_status IN ('unmatched', 'ignored') AND movie_number IS NULL AND video_item_id IS NULL)
                    )
                )
            """
        )

    database.execute_sql(
        """
        CREATE INDEX IF NOT EXISTS media_library_match_valid
            ON media (library_id, match_status, valid)
        """
    )
    database.execute_sql(
        """
        CREATE INDEX IF NOT EXISTS media_library_folder_path
            ON media (library_id, folder_path)
            WHERE folder_path IS NOT NULL
        """
    )
    database.execute_sql(
        """
        CREATE INDEX IF NOT EXISTS media_library_external_file_id
            ON media (library_id, external_file_id)
            WHERE external_file_id IS NOT NULL
        """
    )
    database.execute_sql(
        """
        CREATE INDEX IF NOT EXISTS media_library_scan_root_relpath
            ON media (library_id, scan_root_key, relative_path)
            WHERE relative_path IS NOT NULL
        """
    )

    database.execute_sql(
        """
        CREATE TABLE IF NOT EXISTS library_folder_meta (
            id SERIAL PRIMARY KEY,
            library_id INTEGER NOT NULL REFERENCES media_library(id) ON DELETE CASCADE,
            folder_path VARCHAR(2048) NOT NULL,
            display_name VARCHAR(255) NULL,
            cover_media_id INTEGER NULL REFERENCES media(id) ON DELETE SET NULL,
            cover_image_id INTEGER NULL REFERENCES image(id) ON DELETE SET NULL,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT library_folder_meta_library_path_unique UNIQUE (library_id, folder_path)
        )
        """
    )
