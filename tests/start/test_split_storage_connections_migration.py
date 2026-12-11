"""存量 media_library 无感拆迁为 storage_connection + 双模式媒体库迁移测试。"""

from __future__ import annotations

import json
from importlib import import_module


def test_split_storage_connections_and_external_scan_migrations(test_db):
    mig_a = import_module(
        "src.start.migrations.versions.20261212_01_split_storage_connections"
    )
    mig_b = import_module(
        "src.start.migrations.versions.20261212_02_add_external_scan_and_unmatched"
    )

    # 回退到拆层前的旧表结构（无 storage_connection、media_library 持 provider_config/account_key）。
    test_db.execute_sql("DROP TABLE IF EXISTS library_folder_meta CASCADE")
    test_db.execute_sql("ALTER TABLE media DROP CONSTRAINT IF EXISTS media_owner_match_status_check")
    for col in (
        "scan_root_key",
        "relative_path",
        "folder_path",
        "external_file_id",
        "match_status",
        "match_error_reason",
        "match_error_detail",
        "parsed_movie_number",
        "nfo_fingerprint",
        "preview_image_id",
    ):
        test_db.execute_sql(f'ALTER TABLE media DROP COLUMN IF EXISTS "{col}" CASCADE')

    test_db.execute_sql("ALTER TABLE media_library DROP CONSTRAINT IF EXISTS media_library_mode_content_kind_check")
    for col in (
        "connection_id",
        "library_mode",
        "content_kind",
        "library_config",
        "scan_settings",
        "default_view_mode",
        "last_scan_at",
        "last_scan_summary",
    ):
        test_db.execute_sql(f'ALTER TABLE media_library DROP COLUMN IF EXISTS "{col}" CASCADE')
    test_db.execute_sql("DROP TABLE IF EXISTS storage_connection CASCADE")
    test_db.execute_sql(
        """
        ALTER TABLE media_library
            ADD COLUMN provider_config TEXT NOT NULL DEFAULT '{}',
            ADD COLUMN account_key VARCHAR(255) NULL
        """
    )

    # 写入存量 5 个媒体库：2 个同账号 cloud115（新旧不同凭据）+ 2 个 local + 1 个 guangyapan。
    test_db.execute_sql(
        """
        INSERT INTO media_library (name, provider_key, provider_config, account_key, created_at, updated_at)
        VALUES
          ('115老库', 'cloud115', %s, 'uid-1', '2025-01-01 00:00:00', '2025-01-01 00:00:00'),
          ('115新库', 'cloud115', %s, 'uid-1', '2025-02-01 00:00:00', '2025-02-02 00:00:00'),
          ('本地库A', 'local', %s, NULL, '2025-01-01 00:00:00', '2025-01-01 00:00:00'),
          ('本地库B', 'local', %s, NULL, '2025-01-02 00:00:00', '2025-01-02 00:00:00'),
          ('光鸭主库', 'guangyapan', %s, 'gy-9', '2025-03-01 00:00:00', '2025-03-01 00:00:00')
        """,
        (
            json.dumps({"web_cookie": "UID=legacy_web", "device_app": "wechatmini", "device_cookie": "old-cookie", "account_uid": "uid-1", "media_root_path": "/m1", "media_root_cid": "11"}),
            json.dumps({"web_cookie": "", "device_cookie": "new-cookie", "account_uid": "uid-1", "media_root_path": "/m2", "media_root_cid": "22"}),
            json.dumps({"media_root_path": "/mnt/a", "manual_import_root_path": "/mnt/in_a"}),
            json.dumps({"media_root_path": "/mnt/b", "manual_import_root_path": "/mnt/in_b"}),
            json.dumps({"refresh_token": "gy.token", "account_uid": "gy-9", "media_root_path": "/gm", "media_root_id": "g1"}),
        ),
    )

    # 执行迁移 A 和 迁移 B（并校验幂等重跑）
    mig_a.migrate(test_db)
    mig_b.migrate(test_db)
    mig_a.migrate(test_db)
    mig_b.migrate(test_db)

    conns = test_db.execute_sql(
        "SELECT id, provider_key, account_key, connection_config FROM storage_connection ORDER BY provider_key"
    ).fetchall()
    # 应合并为 3 个连接：1 个 cloud115（uid-1）+ 1 个 guangyapan（gy-9）+ 1 个 local
    assert len(conns) == 3
    by_provider = {row[1]: row for row in conns}
    cloud_cfg = json.loads(by_provider["cloud115"][3])
    assert cloud_cfg["device_cookie"] == "new-cookie"
    assert "media_root_path" not in cloud_cfg

    gy_cfg = json.loads(by_provider["guangyapan"][3])
    assert gy_cfg["refresh_token"] == "gy.token"
    assert "media_root_path" not in gy_cfg

    libs = test_db.execute_sql(
        "SELECT name, connection_id, library_mode, content_kind, library_config FROM media_library ORDER BY name"
    ).fetchall()
    assert len(libs) == 5
    lib_map = {row[0]: row for row in libs}
    assert lib_map["115老库"][1] == lib_map["115新库"][1] == by_provider["cloud115"][0]
    assert lib_map["本地库A"][1] == lib_map["本地库B"][1] == by_provider["local"][0]
    assert all(row[2] == "managed" and row[3] is None for row in libs)
    assert "device_cookie" not in json.loads(lib_map["115老库"][4])
    assert json.loads(lib_map["115老库"][4])["media_root_path"] == "/m1"
    assert "refresh_token" not in json.loads(lib_map["光鸭主库"][4])
    cloud115_cfg = json.loads(by_provider["cloud115"][3])
    assert cloud115_cfg["device_cookie"] == "new-cookie"
    assert cloud115_cfg["web_cookie"] == "UID=legacy_web"
    assert cloud115_cfg["device_app"] == "wechatmini"
