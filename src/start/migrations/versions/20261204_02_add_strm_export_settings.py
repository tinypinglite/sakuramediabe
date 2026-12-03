"""新增全局 STRM 导出与代理配置单例表。"""

import secrets

name = "20261204_02_add_strm_export_settings"


def migrate(database) -> None:
    database.execute_sql(
        """
        CREATE TABLE IF NOT EXISTS strm_export_settings (
            id SERIAL PRIMARY KEY,
            enabled BOOLEAN NOT NULL DEFAULT FALSE,
            export_root_path VARCHAR(1024) NOT NULL DEFAULT '',
            base_url VARCHAR(1024) NOT NULL DEFAULT '',
            library_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
            export_extrafanart BOOLEAN NOT NULL DEFAULT FALSE,
            signing_secret VARCHAR(128) NOT NULL,
            secret_rotated_at TIMESTAMP NULL,
            created_at TIMESTAMP NOT NULL,
            updated_at TIMESTAMP NOT NULL,
            CONSTRAINT strm_export_settings_singleton CHECK (id = 1)
        )
        """
    )
    database.execute_sql(
        """
        INSERT INTO strm_export_settings (
            id,
            enabled,
            export_root_path,
            base_url,
            library_ids,
            export_extrafanart,
            signing_secret,
            secret_rotated_at,
            created_at,
            updated_at
        ) VALUES (
            1, FALSE, '', '', '[]'::jsonb, FALSE, %s, NULL,
            CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
        )
        ON CONFLICT (id) DO NOTHING
        """,
        (secrets.token_urlsafe(32),),
    )
    database.execute_sql(
        """
        UPDATE strm_export_settings
        SET signing_secret = %s
        WHERE id = 1 AND signing_secret = ''
        """,
        (secrets.token_urlsafe(32),),
    )
