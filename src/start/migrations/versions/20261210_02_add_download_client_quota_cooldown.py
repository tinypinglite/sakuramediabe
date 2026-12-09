"""新增下载器离线配额冷却截止时间与原因列。"""

from __future__ import annotations

name = "20261210_02_add_download_client_quota_cooldown"


def migrate(database) -> None:
    database.execute_sql(
        "ALTER TABLE download_client "
        "ADD COLUMN IF NOT EXISTS quota_exhausted_until TIMESTAMP NULL"
    )
    database.execute_sql(
        "ALTER TABLE download_client "
        "ADD COLUMN IF NOT EXISTS quota_exhausted_reason VARCHAR(255) NULL"
    )
