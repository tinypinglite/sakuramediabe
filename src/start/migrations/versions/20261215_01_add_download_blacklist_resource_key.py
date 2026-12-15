"""Upgrade download resource blacklist to protocol-neutral resource_key.

Existing BT blacklist entries are backfilled as ``bt:<info_hash>``; ``info_hash``
becomes nullable and non-unique so eD2k/HTTP resources can also be blacklisted.
New databases receive these columns and indexes directly from ``create_tables``.
"""

from __future__ import annotations

name = "20261215_01_add_download_blacklist_resource_key"


def migrate(database) -> None:
    database.execute_sql(
        "ALTER TABLE download_resource_blacklist "
        "ADD COLUMN IF NOT EXISTS resource_key VARCHAR(255) NULL"
    )
    database.execute_sql(
        "ALTER TABLE download_resource_blacklist "
        "DROP CONSTRAINT IF EXISTS download_resource_blacklist_info_hash_key"
    )
    database.execute_sql(
        "ALTER TABLE download_resource_blacklist "
        "DROP CONSTRAINT IF EXISTS downloadresourceblacklist_info_hash"
    )
    database.execute_sql(
        "DROP INDEX IF EXISTS downloadresourceblacklist_info_hash"
    )
    database.execute_sql(
        "UPDATE download_resource_blacklist "
        "SET resource_key = 'bt:' || lower(trim(info_hash)), "
        "info_hash = lower(trim(info_hash)) "
        "WHERE (resource_key IS NULL OR trim(resource_key) = '') "
        "AND info_hash IS NOT NULL AND trim(info_hash) <> ''"
    )
    database.execute_sql(
        "UPDATE download_resource_blacklist "
        "SET info_hash = lower(trim(info_hash)) "
        "WHERE info_hash IS NOT NULL AND info_hash <> lower(trim(info_hash))"
    )
    database.execute_sql(
        "DELETE FROM download_resource_blacklist "
        "WHERE resource_key IS NULL OR trim(resource_key) = ''"
    )
    database.execute_sql(
        "DELETE FROM download_resource_blacklist a "
        "USING download_resource_blacklist b "
        "WHERE a.resource_key = b.resource_key AND a.id > b.id"
    )
    database.execute_sql(
        "ALTER TABLE download_resource_blacklist "
        "ALTER COLUMN resource_key SET NOT NULL"
    )
    database.execute_sql(
        "ALTER TABLE download_resource_blacklist "
        "ALTER COLUMN info_hash DROP NOT NULL"
    )
    database.execute_sql(
        "CREATE UNIQUE INDEX IF NOT EXISTS downloadresourceblacklist_resource_key "
        "ON download_resource_blacklist (resource_key)"
    )
    database.execute_sql(
        "CREATE INDEX IF NOT EXISTS downloadresourceblacklist_info_hash "
        "ON download_resource_blacklist (info_hash)"
    )
