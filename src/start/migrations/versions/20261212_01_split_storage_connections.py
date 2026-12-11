"""拆分存储连接表 storage_connection 并演进 media_library 为双模式媒体库。"""

from __future__ import annotations

import json
from typing import Any

name = "20261212_01_split_storage_connections"

# 仅用于纯数据迁移拆分，不依赖运行时加载插件。
_CONNECTION_CONFIG_KEYS: dict[str, frozenset[str]] = {
    "cloud115": frozenset({"web_cookie", "device_app", "device_cookie", "account_uid"}),
    "guangyapan": frozenset({"refresh_token", "account_uid", "account_state"}),
    "local": frozenset(),
}

_PROVIDER_DEFAULT_LABELS: dict[str, str] = {
    "local": "本地存储",
    "cloud115": "115 网盘",
    "guangyapan": "光鸭云盘",
}


def _parse_json_object(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            decoded = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        if isinstance(decoded, dict):
            return decoded
    return {}


def _allocate_name(used_names: set[str], preferred: str) -> str:
    base = (preferred or "存储连接").strip()[:240] or "存储连接"
    if base not in used_names:
        used_names.add(base)
        return base
    index = 2
    while True:
        candidate = f"{base} #{index}"
        if candidate not in used_names:
            used_names.add(candidate)
            return candidate
        index += 1


def _has_column(database, table: str, column: str) -> bool:
    cursor = database.execute_sql(
        """
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = %s
          AND column_name = %s
        LIMIT 1
        """,
        (table, column),
    )
    return cursor.fetchone() is not None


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
        CREATE TABLE IF NOT EXISTS storage_connection (
            id SERIAL PRIMARY KEY,
            name VARCHAR(255) NOT NULL UNIQUE,
            provider_key VARCHAR(255) NOT NULL,
            connection_config TEXT NOT NULL DEFAULT '{}',
            account_key VARCHAR(255) NULL,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    database.execute_sql(
        """
        CREATE INDEX IF NOT EXISTS storage_connection_provider_key
            ON storage_connection (provider_key)
        """
    )
    database.execute_sql(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS storage_connection_provider_account_unique
            ON storage_connection (provider_key, account_key)
            WHERE account_key IS NOT NULL AND account_key <> ''
        """
    )

    database.execute_sql(
        """
        ALTER TABLE media_library
            ADD COLUMN IF NOT EXISTS connection_id INTEGER NULL
                REFERENCES storage_connection(id) ON DELETE RESTRICT,
            ADD COLUMN IF NOT EXISTS library_mode VARCHAR(32) NOT NULL DEFAULT 'managed',
            ADD COLUMN IF NOT EXISTS content_kind VARCHAR(32) NULL,
            ADD COLUMN IF NOT EXISTS library_config TEXT NOT NULL DEFAULT '{}',
            ADD COLUMN IF NOT EXISTS scan_settings TEXT NOT NULL DEFAULT '{}',
            ADD COLUMN IF NOT EXISTS default_view_mode VARCHAR(32) NOT NULL DEFAULT 'auto',
            ADD COLUMN IF NOT EXISTS last_scan_at TIMESTAMP NULL,
            ADD COLUMN IF NOT EXISTS last_scan_summary TEXT NULL
        """
    )
    database.execute_sql(
        """
        CREATE INDEX IF NOT EXISTS media_library_connection_id
            ON media_library (connection_id)
        """
    )
    database.execute_sql(
        """
        CREATE INDEX IF NOT EXISTS media_library_mode_kind
            ON media_library (library_mode, content_kind)
        """
    )

    has_legacy_provider_config = _has_column(database, "media_library", "provider_config")
    has_legacy_account_key = _has_column(database, "media_library", "account_key")

    select_cols = [
        "id",
        "name",
        "provider_key",
        "provider_config" if has_legacy_provider_config else "library_config",
        "account_key" if has_legacy_account_key else "NULL",
    ]
    rows = database.execute_sql(
        f"""
        SELECT {", ".join(select_cols)}
        FROM media_library
        WHERE connection_id IS NULL
        ORDER BY updated_at DESC, id DESC
        """
    ).fetchall()

    existing_names = {
        row[0]
        for row in database.execute_sql("SELECT name FROM storage_connection").fetchall()
    }
    existing_by_account: dict[tuple[str, str], int] = {
        (row[1], row[2]): int(row[0])
        for row in database.execute_sql(
            """
            SELECT id, provider_key, account_key
            FROM storage_connection
            WHERE account_key IS NOT NULL AND account_key <> ''
            """
        ).fetchall()
    }

    # 按 (provider_key, account_key) 分组；local 无 account_key 时合并为一个默认本地连接。
    groups: dict[tuple[str, str, str], list[tuple[int, str, str, dict[str, Any], str | None]]] = {}
    for lib_id, lib_name, provider_key, raw_cfg, raw_account in rows:
        cfg = _parse_json_object(raw_cfg)
        account_key = (raw_account or "").strip() or None
        if account_key is not None:
            group_key = ("account", provider_key, account_key)
        elif provider_key == "local":
            group_key = ("local", provider_key, "")
        else:
            group_key = ("single", provider_key, str(lib_id))
        groups.setdefault(group_key, []).append(
            (int(lib_id), str(lib_name), str(provider_key), cfg, account_key)
        )

    for (kind, provider_key, _scope), members in groups.items():
        # 按 updated_at DESC 排序：从旧到新合并非空连接字段，最新值优先同时保留旧库互补字段。
        first_id, first_name, _, _, account_key = members[0]
        conn_keys = _CONNECTION_CONFIG_KEYS.get(provider_key, frozenset())
        conn_cfg: dict[str, object] = {}
        for _, _, _, member_cfg, _ in reversed(members):
            for k in conn_keys:
                if k not in member_cfg:
                    continue
                val = member_cfg[k]
                if val not in (None, "") or k not in conn_cfg:
                    conn_cfg[k] = val

        connection_id: int | None = None
        if account_key is not None:
            connection_id = existing_by_account.get((provider_key, account_key))

        if connection_id is None:
            if len(members) == 1 and kind != "local":
                preferred = first_name
            elif kind == "local":
                preferred = _PROVIDER_DEFAULT_LABELS["local"]
            else:
                label = _PROVIDER_DEFAULT_LABELS.get(provider_key, provider_key)
                preferred = f"{label} ({account_key})" if account_key else label
            conn_name = _allocate_name(existing_names, preferred)
            cursor = database.execute_sql(
                """
                INSERT INTO storage_connection (
                    name, provider_key, connection_config, account_key,
                    created_at, updated_at
                ) VALUES (%s, %s, %s, %s, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                RETURNING id
                """,
                (
                    conn_name,
                    provider_key,
                    json.dumps(conn_cfg, ensure_ascii=False),
                    account_key,
                ),
            )
            connection_id = int(cursor.fetchone()[0])
            if account_key is not None:
                existing_by_account[(provider_key, account_key)] = connection_id
        elif conn_cfg:
            # 复用已有连接时补齐其中缺失或为空的连接字段，避免丢弃老库凭据。
            existing_row = database.execute_sql(
                "SELECT connection_config FROM storage_connection WHERE id = %s",
                (connection_id,),
            ).fetchone()
            if existing_row is not None:
                existing_cfg = _parse_json_object(existing_row[0])
                merged_existing = dict(existing_cfg)
                changed = False
                for k, v in conn_cfg.items():
                    if v not in (None, "") and merged_existing.get(k) in (None, ""):
                        merged_existing[k] = v
                        changed = True
                if changed:
                    database.execute_sql(
                        """
                        UPDATE storage_connection
                        SET connection_config = %s, updated_at = CURRENT_TIMESTAMP
                        WHERE id = %s
                        """,
                        (json.dumps(merged_existing, ensure_ascii=False), connection_id),
                    )

        for lib_id, _, _, cfg, _ in members:
            lib_cfg = {k: v for k, v in cfg.items() if k not in conn_keys}
            database.execute_sql(
                """
                UPDATE media_library
                SET connection_id = %s,
                    library_mode = 'managed',
                    content_kind = NULL,
                    library_config = %s
                WHERE id = %s
                """,
                (connection_id, json.dumps(lib_cfg, ensure_ascii=False), lib_id),
            )

    database.execute_sql(
        "ALTER TABLE media_library ALTER COLUMN connection_id SET NOT NULL"
    )
    if not _has_constraint(
        database, "media_library", "media_library_mode_content_kind_check"
    ):
        database.execute_sql(
            """
            ALTER TABLE media_library
                ADD CONSTRAINT media_library_mode_content_kind_check
                CHECK (
                    (library_mode = 'managed' AND content_kind IS NULL)
                    OR
                    (library_mode = 'external_scan' AND content_kind IN ('jav', 'video'))
                )
            """
        )
    if has_legacy_provider_config:
        database.execute_sql("ALTER TABLE media_library DROP COLUMN provider_config")
    if has_legacy_account_key:
        database.execute_sql("ALTER TABLE media_library DROP COLUMN account_key")
