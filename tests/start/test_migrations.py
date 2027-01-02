import json
from datetime import datetime
from importlib import import_module
from pathlib import Path
from types import ModuleType

import pytest

from src.model import (
    Actor,
    BackgroundTaskRun,
    DownloadClient,
    DownloadSelectionPolicy,
    DownloadSubmissionRecord,
    DownloadTask,
    Image,
    Media,
    MediaLibrary,
    Movie,
    Playlist,
    PlaylistMovie,
    SchemaMigration,
    SystemNotification,
)
from src.start.migrations.runner import (
    CONSOLIDATED_MIGRATION_NAME,
    MigrationExecution,
    _list_migration_modules,
    run_pending_migrations,
)
from tests.conftest import TEST_MODELS

V0421_BASE_MIGRATION_NAME = "20260816_01_add_movie_field_owners"


def _load_migration_module(name: str) -> ModuleType:
    return import_module(f"src.start.migrations.versions.{name}")


def _schema_migration_names(database) -> list[str]:
    with database.bind_ctx([SchemaMigration], bind_refs=False, bind_backrefs=False):
        return [
            item.name
            for item in SchemaMigration.select().order_by(SchemaMigration.id)
        ]


def _column_names(database, table_name: str) -> set[str]:
    return {column.name for column in database.get_columns(table_name)}


def _drop_columns(database, table_name: str, column_names: tuple[str, ...]) -> None:
    for column_name in column_names:
        database.execute_sql(
            f'ALTER TABLE "{table_name}" DROP COLUMN "{column_name}" CASCADE'
        )


def _create_legacy_task_tables(database) -> None:
    # 只构造 v0.4.21 收敛迁移需要读取的列，避免测试重新依赖已删除的旧模型。
    database.execute_sql(
        """
        CREATE TABLE resource_task_attempt (
            id SERIAL PRIMARY KEY
        )
        """
    )
    database.execute_sql(
        """
        CREATE TABLE resource_task_state (
            id SERIAL PRIMARY KEY,
            task_key VARCHAR(64) NOT NULL,
            resource_type VARCHAR(32) NOT NULL,
            resource_id INTEGER NOT NULL,
            state VARCHAR(32) NOT NULL,
            attempt_count INTEGER NOT NULL DEFAULT 0,
            retry_round INTEGER NOT NULL DEFAULT 0,
            last_attempted_at TIMESTAMP NULL,
            last_succeeded_at TIMESTAMP NULL,
            next_retry_at TIMESTAMP NULL,
            error_code VARCHAR(64) NULL,
            last_error TEXT NULL,
            last_error_at TIMESTAMP NULL
        )
        """
    )


def test_download_selection_policy_migration_seeds_legacy_rules_idempotently(
    clean_db,
):
    migration = _load_migration_module("20261030_01_add_download_selection_policy")

    migration.migrate(clean_db)
    migration.migrate(clean_db)

    clean_db.bind([DownloadSelectionPolicy], bind_refs=False, bind_backrefs=False)
    policy = DownloadSelectionPolicy.get_by_id(1)
    assert policy.version == 1
    assert policy.rules["min_size_bytes"] == 1024**3
    assert policy.rules["max_size_bytes"] == 40 * 1024**3
    assert policy.rules["ranking"] == ["size_desc"]


def test_run_pending_migrations_rejects_v0421_base(clean_db):
    clean_db.create_tables([SchemaMigration])
    SchemaMigration.create(name=V0421_BASE_MIGRATION_NAME)

    with pytest.raises(ValueError, match="unsupported_migration_source"):
        run_pending_migrations(clean_db)

    assert CONSOLIDATED_MIGRATION_NAME not in _schema_migration_names(clean_db)


def test_run_pending_migrations_rejects_unsupported_legacy_schema(clean_db):
    clean_db.execute_sql(
        "CREATE TABLE legacy_movie (id SERIAL PRIMARY KEY, title TEXT NOT NULL)"
    )

    with pytest.raises(ValueError, match="unsupported_migration_source"):
        run_pending_migrations(clean_db)

    assert CONSOLIDATED_MIGRATION_NAME not in _schema_migration_names(clean_db)


def test_run_pending_migrations_supports_fresh_database_and_is_idempotent(clean_db):
    first_summary = run_pending_migrations(clean_db)
    second_summary = run_pending_migrations(clean_db)

    assert first_summary.applied_count == 1
    assert second_summary.applied_count == 0
    assert _schema_migration_names(clean_db) == [CONSOLIDATED_MIGRATION_NAME]


def test_run_pending_migrations_completes_fresh_current_schema_after_model_creation(clean_db):
    first_summary = run_pending_migrations(clean_db)
    clean_db.bind(TEST_MODELS, bind_refs=False, bind_backrefs=False)
    clean_db.create_tables(TEST_MODELS)

    second_summary = run_pending_migrations(clean_db)

    expected_names = [module.name for module in _list_migration_modules()]
    assert expected_names[0] == CONSOLIDATED_MIGRATION_NAME
    assert first_summary.applied_count == 1
    assert second_summary.executed == [
        MigrationExecution(name=name, applied=name != CONSOLIDATED_MIGRATION_NAME)
        for name in expected_names
    ]
    assert _schema_migration_names(clean_db) == expected_names


def test_task_run_scope_key_migration_backfills_active_library_tasks(clean_db):
    clean_db.create_tables([BackgroundTaskRun])
    single = BackgroundTaskRun.create(
        task_key="library_import",
        task_name="single",
        trigger_type="manual",
        state="pending",
        mutex_key="library_import:3",
        params={"media_kind": "video", "library_id": 3, "source_ref": {}},
    )
    retry = BackgroundTaskRun.create(
        task_key="library_import",
        task_name="retry",
        trigger_type="manual",
        state="running",
        mutex_key="library_import:4",
        params={
            "mode": "retry_failed_file",
            "failure_item": {"library_id": 4},
        },
    )
    transfer = BackgroundTaskRun.create(
        task_key="media_storage_transfer",
        task_name="transfer",
        trigger_type="manual",
        state="pending",
        mutex_key="library_import:5",
        params={"target_library_id": 5},
    )
    completed = BackgroundTaskRun.create(
        task_key="library_import",
        task_name="completed",
        trigger_type="manual",
        state="completed",
        params={"library_id": 6},
    )

    migration = _load_migration_module("20261023_02_add_task_run_scope_key")
    migration.migrate(clean_db)
    migration.migrate(clean_db)

    assert BackgroundTaskRun.get_by_id(single.id).scope_key == "library_import:3"
    assert BackgroundTaskRun.get_by_id(retry.id).scope_key == "library_import:4"
    assert BackgroundTaskRun.get_by_id(transfer.id).scope_key == "library_import:5"
    # 终态行不参与执行互斥，迁移不回填。
    assert BackgroundTaskRun.get_by_id(completed.id).scope_key is None


def test_download_task_remote_seen_migration_backfills_existing_rows(clean_db):
    clean_db.bind(TEST_MODELS, bind_refs=False, bind_backrefs=False)
    clean_db.create_tables(TEST_MODELS)
    # 模拟加列之前的结构：删掉新列后写入一行存量任务。
    _drop_columns(clean_db, "download_task", ("remote_seen_at",))
    library = MediaLibrary.create(
        name="remote-seen-migration",
        provider_key="test",
        provider_config={},
    )
    client = DownloadClient.create(
        name="remote-seen-migration-client",
        library=library,
        provider_config={},
    )
    task = DownloadTask.create(
        client=client,
        remote_id="legacy",
        name="legacy",
        state="downloading",
        progress=0,
        import_status="pending",
    )

    migration = _load_migration_module("20261007_02_add_download_task_remote_seen_at")
    migration.migrate(clean_db)
    backfilled = DownloadTask.get_by_id(task.id)
    assert backfilled.remote_seen_at is not None
    assert "remote_seen_at" in _column_names(clean_db, "download_task")

    # 幂等：重复执行不报错，也不覆盖已有的可见时间。
    sentinel = datetime(2020, 1, 1)
    DownloadTask.update(remote_seen_at=sentinel).where(
        DownloadTask.id == task.id
    ).execute()
    migration.migrate(clean_db)
    assert DownloadTask.get_by_id(task.id).remote_seen_at == sentinel


def test_download_source_identity_migration_backfills_bt_rows(clean_db):
    clean_db.bind(TEST_MODELS, bind_refs=False, bind_backrefs=False)
    clean_db.create_tables(TEST_MODELS)
    record = DownloadSubmissionRecord.create(
        client_id=1,
        movie_number="TEST-001",
        indexer_name="manual",
        title="TEST-001",
        source_uri=f"magnet:?xt=urn:btih:{'a' * 40}",
        info_hash="a" * 40,
    )
    _drop_columns(
        clean_db,
        "download_submission_record",
        ("source_kind", "resource_key"),
    )

    migration = _load_migration_module("20261103_01_add_download_source_identity")
    migration.migrate(clean_db)
    migration.migrate(clean_db)

    current = DownloadSubmissionRecord.get_by_id(record.id)
    assert current.source_kind == "magnet"
    assert current.resource_key == f"bt:{'a' * 40}"
    assert {"source_kind", "resource_key"} <= _column_names(
        clean_db, "download_submission_record"
    )
    assert "downloadsubmissionrecord_client_id_resource_key" in {
        index.name for index in clean_db.get_indexes("download_submission_record")
    }


def test_run_pending_migrations_rejects_current_schema_without_base_marker(clean_db):
    clean_db.bind(TEST_MODELS, bind_refs=False, bind_backrefs=False)
    clean_db.create_tables(TEST_MODELS)

    with pytest.raises(ValueError, match="unsupported_migration_source"):
        run_pending_migrations(clean_db)


def test_widen_download_title_migration_allows_long_titles(clean_db):
    clean_db.bind(TEST_MODELS, bind_refs=False, bind_backrefs=False)
    clean_db.create_tables(TEST_MODELS)
    # 模拟旧结构：两列仍是 varchar(255)，超过 255 字符的种子标题无法入库。
    clean_db.execute_sql(
        "ALTER TABLE download_submission_record ALTER COLUMN title TYPE VARCHAR(255)"
    )
    clean_db.execute_sql(
        "ALTER TABLE download_task ALTER COLUMN name TYPE VARCHAR(255)"
    )
    # 模拟用户已按 issue 临时方案自行把 title 改成 text，迁移应跳过该列。
    clean_db.execute_sql(
        "ALTER TABLE download_submission_record ALTER COLUMN title TYPE TEXT"
    )
    long_title = "T" * 321

    migration = _load_migration_module("20261007_01_widen_download_title_columns")
    migration.migrate(clean_db)

    record = DownloadSubmissionRecord.create(
        client_id=1,
        movie_number="TEST-001",
        indexer_name="indexer",
        title=long_title,
        source_uri=f"magnet:?xt=urn:btih:{'0' * 40}",
        info_hash="0" * 40,
    )
    library = MediaLibrary.create(
        name="widen-download-title",
        provider_key="test",
        provider_config={},
    )
    client = DownloadClient.create(
        name="widen-download-title-client",
        library=library,
        provider_config={},
    )
    task = DownloadTask.create(
        client=client,
        movie="TEST-001",
        remote_id="widen-download-title-remote",
        name=long_title,
        state="queued",
        progress=0,
        import_status="pending",
    )
    assert DownloadSubmissionRecord.get_by_id(record.id).title == long_title
    assert DownloadTask.get_by_id(task.id).name == long_title

    # 用户已自行改成 text 的库：重跑不报错、数据保留。
    migration.migrate(clean_db)
    assert DownloadSubmissionRecord.get_by_id(record.id).title == long_title
    assert DownloadTask.get_by_id(task.id).name == long_title


def test_consolidated_migration_upgrades_v0421_schema_and_preserves_required_memory(clean_db):
    clean_db.bind(TEST_MODELS, bind_refs=False, bind_backrefs=False)
    clean_db.create_tables(TEST_MODELS)
    clean_db.execute_sql(
        "ALTER TABLE movie ADD COLUMN is_collection_overridden BOOLEAN NOT NULL DEFAULT FALSE"
    )
    clean_db.execute_sql(
        "ALTER TABLE background_task_run ADD COLUMN owner_pid INTEGER NULL"
    )
    library = MediaLibrary.create(
        name="migration-library",
        provider_key="test",
        provider_config={},
    )
    movie = Movie.create(movie_number="ABP-001", title="title")
    clean_db.execute_sql(
        "UPDATE movie SET is_collection_overridden = TRUE WHERE id = %s",
        (movie.id,),
    )
    media = Media.create(
        movie=movie,
        library=library,
        file_name="ABP-001.mp4",
    )
    client = DownloadClient.create(
        name="migration-client",
        library=library,
        provider_config={},
    )
    download_task = DownloadTask.create(
        client=client,
        movie="ABP-001",
        name="ABP-001",
        remote_id="migration-hash",
        state="completed",
        completed_source_ref={"source": "ABP-001"},
        import_status="running",
    )
    SystemNotification.create(
        category="info",
        title="历史通知",
        content="保留历史内容",
    )
    active_run = BackgroundTaskRun.create(
        task_key="legacy_task",
        task_name="legacy task",
        trigger_type="manual",
        mutex_key="aps:legacy_task",
    )
    SchemaMigration.create(name=V0421_BASE_MIGRATION_NAME)

    _drop_columns(
        clean_db,
        "system_notification",
        ("event_type", "dedupe_key", "resource_type", "resource_id"),
    )
    _drop_columns(
        clean_db,
        "download_task",
        ("import_task_run_id",),
    )
    clean_db.execute_sql(
        "ALTER TABLE movie ADD COLUMN interaction_synced_at TIMESTAMP NULL"
    )
    _drop_columns(
        clean_db,
        "movie",
        (
            "interaction_synced_at",
            "subscription_search_state",
            "subscription_search_attempt_count",
            "subscription_search_retry_round",
            "subscription_search_last_attempted_at",
            "subscription_search_last_succeeded_at",
            "subscription_search_next_retry_at",
            "subscription_search_error_code",
            "subscription_search_last_error",
            "subscription_search_last_error_at",
        ),
    )
    _drop_columns(
        clean_db,
        "media",
        (
            "thumbnail_generation_state",
            "thumbnail_attempt_count",
            "thumbnail_deferred_count",
            "thumbnail_next_retry_at",
            "thumbnail_last_error_code",
            "thumbnail_last_error",
            "thumbnail_terminal_at",
        ),
    )
    _create_legacy_task_tables(clean_db)
    clean_db.execute_sql(
        """
        INSERT INTO resource_task_state (
            task_key, resource_type, resource_id, state, attempt_count,
            last_succeeded_at
        ) VALUES (
            'movie_interaction_sync', 'movie', %s, 'succeeded', 1,
            '2026-08-20 01:02:03'
        )
        """,
        (movie.id,),
    )
    clean_db.execute_sql(
        """
        INSERT INTO resource_task_state (
            task_key, resource_type, resource_id, state, attempt_count,
            next_retry_at, error_code, last_error, last_error_at
        ) VALUES (
            'media_thumbnail_generation', 'media', %s, 'failed_retryable', 2,
            '2026-08-21 01:02:03', 'decoder_error', 'temporary decoder error',
            '2026-08-20 01:02:03'
        )
        """,
        (media.id,),
    )
    clean_db.execute_sql(
        """
        INSERT INTO resource_task_state (
            task_key, resource_type, resource_id, state, attempt_count, retry_round,
            last_attempted_at, error_code, last_error, last_error_at
        ) VALUES (
            'subscribed_movie_auto_download', 'movie', %s, 'exhausted', 3, 2,
            '2026-08-22 01:02:03', 'no_candidate_found', '没有可用资源',
            '2026-08-22 01:02:03'
        )
        """,
        (movie.id,),
    )

    consolidated = _load_migration_module(CONSOLIDATED_MIGRATION_NAME)
    with clean_db.atomic():
        consolidated.migrate(clean_db)
        SchemaMigration.create(name=CONSOLIDATED_MIGRATION_NAME)
    summary = run_pending_migrations(clean_db)

    assert summary.applied_count == len(_list_migration_modules()) - 1
    assert "interaction_synced_at" not in _column_names(clean_db, "movie")
    media_state = clean_db.execute_sql(
        """
        SELECT thumbnail_generation_state, thumbnail_attempt_count,
               thumbnail_next_retry_at, thumbnail_last_error_code
        FROM media WHERE id = %s
        """,
        (media.id,),
    ).fetchone()
    assert media_state == (
        "retry_wait",
        2,
        datetime(2026, 8, 21, 1, 2, 3),
        "decoder_error",
    )
    subscription_state = clean_db.execute_sql(
        """
        SELECT subscription_search_state, subscription_search_attempt_count,
               subscription_search_retry_round, subscription_search_error_code,
               subscription_search_last_error
        FROM movie WHERE id = %s
        """,
        (movie.id,),
    ).fetchone()
    assert subscription_state == (
        "exhausted",
        3,
        2,
        "no_candidate_found",
        "没有可用资源",
    )
    assert clean_db.execute_sql(
        """
        SELECT raw_state, download_speed_bytes, uploaded_speed_bytes,
               downloaded_bytes, total_size_bytes, import_status
        FROM download_task WHERE id = %s
        """,
        (download_task.id,),
    ).fetchone() == ("", 0, 0, 0, 0, "pending")
    assert SystemNotification.select().count() == 0
    migrated_run = BackgroundTaskRun.get_by_id(active_run.id)
    assert migrated_run.state == "failed"
    assert migrated_run.mutex_key is None
    assert {
        "event_type",
        "dedupe_key",
        "resource_type",
        "resource_id",
    } <= _column_names(clean_db, "system_notification")
    assert not clean_db.table_exists("resource_task_state")
    assert not clean_db.table_exists("resource_task_attempt")
    assert not clean_db.table_exists("system_event")
    assert not clean_db.table_exists("subtitle_import_job")
    assert not clean_db.table_exists("video_import_job")
    assert not clean_db.table_exists("import_job")
    assert "is_collection_overridden" not in _column_names(clean_db, "movie")
    assert clean_db.execute_sql(
        "SELECT field_owners FROM movie WHERE id = %s", (movie.id,)
    ).fetchone()[0] == {"is_collection": "host:manual"}
    assert "is_blacklisted" in _column_names(clean_db, "movie")


def test_remove_media_special_tags_migration_drops_data_and_virtual_playlists(clean_db):
    clean_db.bind(TEST_MODELS, bind_refs=False, bind_backrefs=False)
    clean_db.create_tables(TEST_MODELS)
    clean_db.execute_sql(
        "ALTER TABLE media ADD COLUMN special_tags VARCHAR(255) NOT NULL DEFAULT '普通'"
    )
    movie = Movie.create(movie_number="TAG-001", title="tag movie")
    recently_played = Playlist.create(kind="recently_played", name="最近播放")
    custom_playlist = Playlist.create(kind="custom", name="自定义列表")
    virtual_playlist = Playlist.create(kind="vr", name="VR")
    Playlist.create(kind="4k", name="4K")
    PlaylistMovie.create(playlist=recently_played, movie=movie)
    PlaylistMovie.create(playlist=custom_playlist, movie=movie)
    PlaylistMovie.create(playlist=virtual_playlist, movie=movie)

    migration = _load_migration_module("20260826_01_remove_media_special_tags")
    migration.migrate(clean_db)

    assert "special_tags" not in _column_names(clean_db, "media")
    assert [playlist.kind for playlist in Playlist.select().order_by(Playlist.id)] == [
        recently_played.kind,
        custom_playlist.kind,
    ]
    assert {
        (item.playlist.kind, item.movie_id)
        for item in PlaylistMovie.select().order_by(PlaylistMovie.playlist, PlaylistMovie.movie)
    } == {
        (recently_played.kind, movie.id),
        (custom_playlist.kind, movie.id),
    }


@pytest.mark.parametrize('kind', ['jav', 'video'])
def test_media_point_migration_preserves_old_points_and_collection_membership(clean_db, kind):
    from src.model import (
        Image,
        MediaPoint,
        MediaThumbnail,
        MomentCollection,
        MomentCollectionItem,
        VideoItem,
    )

    clean_db.create_tables(TEST_MODELS)
    library = MediaLibrary.create(name='migration', provider_key='demo', provider_config={})
    owner = (
        {'movie': Movie.create(movie_number='MIGRATE-001', title='JAV')}
        if kind == 'jav' else {'video_item': VideoItem.create(title='Video')}
    )
    media = Media.create(library=library, file_name='source.mp4', **owner)
    image = Image.create(origin='saved.webp')
    thumbnail = MediaThumbnail.create(media=media, image=image, offset=42)
    # 用真正的旧字段和级联约束构造升级前的数据。
    _drop_columns(clean_db, 'media_point', ('image_id', 'movie_number', 'video_item_id'))
    clean_db.execute_sql('''
        ALTER TABLE media_point
            ALTER COLUMN media_id SET NOT NULL,
            ALTER COLUMN thumbnail_id SET NOT NULL,
            DROP CONSTRAINT media_point_media_id_fkey,
            DROP CONSTRAINT media_point_thumbnail_id_fkey,
            ADD CONSTRAINT media_point_media_id_fkey FOREIGN KEY (media_id) REFERENCES media(id) ON DELETE CASCADE,
            ADD CONSTRAINT media_point_thumbnail_id_fkey FOREIGN KEY (thumbnail_id) REFERENCES media_thumbnail(id) ON DELETE CASCADE
    ''')
    created_at = datetime(2026, 1, 1, 12, 0)
    point_id = clean_db.execute_sql(
        'INSERT INTO media_point (media_id, thumbnail_id, offset_seconds, created_at, updated_at) '
        'VALUES (%s, %s, 42, %s, %s) RETURNING id',
        (media.id, thumbnail.id, created_at, created_at),
    ).fetchone()[0]
    collection = MomentCollection.create(name='old collection')
    member = MomentCollectionItem.create(collection=collection, point=point_id, position=3)

    migration = _load_migration_module("20260918_01_preserve_media_points")
    migration.migrate(clean_db)
    point = MediaPoint.get_by_id(point_id)
    assert point.image_id == image.id
    assert point.movie_number == media.movie_number and point.video_item_id == media.video_item_id
    assert point.offset_seconds == 42 and point.created_at == created_at
    assert MomentCollectionItem.get_by_id(member.id).position == 3
    Media.delete().where(Media.id == media.id).execute()
    if kind == 'video':
        owner['video_item'].delete_instance(recursive=True)
    point = MediaPoint.get_by_id(point_id)
    assert point.media_id is None and point.thumbnail_id is None
    assert point.image_id == image.id
    assert point.movie_number == media.movie_number and point.video_item_id == media.video_item_id
    assert MomentCollectionItem.get_by_id(member.id).point_id == point_id
    # 当前模型建表后的重复迁移也不能清空已经独立的时刻快照。
    migration.migrate(clean_db)
    assert MediaPoint.get_by_id(point_id).image_id == image.id


def test_remove_orphan_video_items_migration_deletes_empty_videos_and_membership(clean_db):
    from src.model import (
        Image,
        MediaPoint,
        VideoCollection,
        VideoCollectionItem,
        VideoItem,
    )

    clean_db.create_tables(TEST_MODELS)
    library = MediaLibrary.create(name='orphan-cleanup', provider_key='demo', provider_config={})
    orphan = VideoItem.create(title='orphan video')
    kept = VideoItem.create(title='kept video')
    kept_media = Media.create(video_item=kept, library=library, file_name='kept.mp4')
    collection = VideoCollection.create(name='mixed collection')
    orphan_link = VideoCollectionItem.create(collection=collection, video_item=orphan, position=0)
    kept_link = VideoCollectionItem.create(collection=collection, video_item=kept, position=1)
    image = Image.create(origin='orphan.webp')
    point = MediaPoint.create(image=image, video_item_id=orphan.id, offset_seconds=10)

    migration = _load_migration_module("20260927_01_remove_orphan_video_items")
    migration.migrate(clean_db)

    assert VideoItem.get_or_none(VideoItem.id == orphan.id) is None
    assert not VideoCollectionItem.select().where(VideoCollectionItem.id == orphan_link.id).exists()
    assert VideoItem.get_or_none(VideoItem.id == kept.id) is not None
    assert Media.get_or_none(Media.id == kept_media.id) is not None
    assert VideoCollectionItem.get_by_id(kept_link.id).video_item_id == kept.id
    # 时刻是无外键的展示快照，不随条目删除。
    assert MediaPoint.get_by_id(point.id).video_item_id == orphan.id
    # 重复执行幂等：有效条目与成员不受影响。
    migration.migrate(clean_db)
    assert VideoCollectionItem.get_by_id(kept_link.id).video_item_id == kept.id


def test_remove_generated_thin_cover_migration_clears_only_skipped_movies(clean_db, monkeypatch, tmp_path):
    import zipfile

    from src.common.media_paths import (
        movie_asset_relative_dir,
        normalize_asset_dir_name,
    )
    from src.config.config import settings

    clean_db.create_tables(TEST_MODELS)
    image_root = tmp_path / "assets"
    monkeypatch.setattr(settings.media, "import_image_root_path", str(image_root))

    def relative_dir(movie_number: str) -> str:
        return movie_asset_relative_dir(normalize_asset_dir_name(movie_number)).as_posix()

    def create_movie(movie_number: str, thin_name: str):
        directory = relative_dir(movie_number)
        cover = Image.create(origin=f"{directory}/cover.jpg")
        thin = Image.create(origin=f"{directory}/{thin_name}")
        movie = Movie.create(
            movie_number=movie_number,
            title=movie_number,
            cover_image=cover,
            thin_cover_image=thin,
        )
        return movie, thin

    def write_pack(movie_number: str, entry_names: list[str]) -> Path:
        directory = image_root / relative_dir(movie_number)
        directory.mkdir(parents=True, exist_ok=True)
        pack_path = directory / "assets.zip"
        with zipfile.ZipFile(pack_path, "w", zipfile.ZIP_STORED) as archive:
            for entry_name in entry_names:
                archive.writestr(entry_name, f"bytes:{entry_name}".encode())
        return pack_path

    def pack_entries(pack_path: Path) -> list[str]:
        with zipfile.ZipFile(pack_path) as archive:
            return archive.namelist()

    packed_movie, packed_thin = create_movie("FC2-4811064", "thin-cover.jpg")
    packed_path = write_pack("FC2-4811064", ["cover.jpg", "thin-cover.jpg"])
    loose_movie, loose_thin = create_movie("HEYZO-0733", "thin-cover.webp")
    loose_dir = image_root / relative_dir("HEYZO-0733")
    loose_dir.mkdir(parents=True, exist_ok=True)
    (loose_dir / "cover.webp").write_bytes(b"cover")
    (loose_dir / "thin-cover.webp").write_bytes(b"thin")
    western_movie, western_thin = create_movie("blacked.16.12.16", "thin-cover.jpg")
    western_path = write_pack("blacked.16.12.16", ["cover.jpg", "thin-cover.jpg"])
    numeric_movie, numeric_thin = create_movie("051325_100", "thin-cover.jpg")
    numeric_path = write_pack("051325_100", ["cover.jpg", "thin-cover.jpg"])
    kept_movie, kept_thin = create_movie("SSIS-001", "thin-cover.jpg")
    kept_path = write_pack("SSIS-001", ["cover.jpg", "thin-cover.jpg"])
    plot_movie, plot_thin = create_movie("FC2-999999", "plot-0.jpg")

    migration = _load_migration_module(
        "20261006_01_remove_generated_thin_cover_for_skipped_movies"
    )
    migration.migrate(clean_db)

    for movie, thin in (
        (packed_movie, packed_thin),
        (loose_movie, loose_thin),
        (western_movie, western_thin),
        (numeric_movie, numeric_thin),
    ):
        assert Movie.get_by_id(movie.id).thin_cover_image_id is None
        assert Image.get_or_none(Image.id == thin.id) is None

    assert pack_entries(packed_path) == ["cover.jpg"]
    assert not (loose_dir / "thin-cover.webp").exists()
    assert (loose_dir / "cover.webp").exists()
    assert pack_entries(western_path) == ["cover.jpg"]
    assert pack_entries(numeric_path) == ["cover.jpg"]

    assert Movie.get_by_id(kept_movie.id).thin_cover_image_id == kept_thin.id
    assert Image.get_or_none(Image.id == kept_thin.id) is not None
    assert sorted(pack_entries(kept_path)) == ["cover.jpg", "thin-cover.jpg"]

    assert Movie.get_by_id(plot_movie.id).thin_cover_image_id == plot_thin.id
    assert Image.get_or_none(Image.id == plot_thin.id) is not None

    # 幂等：重跑不改变任何状态。
    migration.migrate(clean_db)
    assert Movie.get_by_id(packed_movie.id).thin_cover_image_id is None
    assert Movie.get_by_id(kept_movie.id).thin_cover_image_id == kept_thin.id



def test_detach_user_asset_images_migration(clean_db, monkeypatch, tmp_path):
    import zipfile

    from src.config.config import settings
    from src.model import (
        Image,
        MediaPoint,
        MediaThumbnail,
        VideoItem,
    )
    from src.service.playback import media_thumbnail_storage

    clean_db.create_tables(TEST_MODELS)
    image_root = tmp_path / "assets"
    monkeypatch.setattr(settings.media, "import_image_root_path", str(image_root))

    library = MediaLibrary.create(name="detach", provider_key="demo", provider_config={})
    movie = Movie.create(movie_number="DETACH-001", title="detach")
    media = Media.create(movie=movie, library=library, file_name="detach.mp4")
    thumbnails_dir = media_thumbnail_storage.thumbnail_directory(media)
    thumbnails_dir.mkdir(parents=True)
    pack_path = media_thumbnail_storage.thumbnail_pack_file(media)
    with zipfile.ZipFile(pack_path, "w", zipfile.ZIP_STORED) as archive:
        archive.writestr("10.webp", b"thumb-10")
        archive.writestr("20.webp", b"thumb-20")

    origin_10 = (thumbnails_dir / "10.webp").relative_to(image_root).as_posix()
    origin_20 = (thumbnails_dir / "20.webp").relative_to(image_root).as_posix()
    image_10 = Image.create(origin=origin_10)
    image_20 = Image.create(origin=origin_20)
    MediaThumbnail.create(media=media, image=image_10, offset=10)
    MediaThumbnail.create(media=media, image=image_20, offset=20)
    point_a = MediaPoint.create(
        image=image_10, movie_number="DETACH-001", offset_seconds=10
    )
    point_b = MediaPoint.create(
        image=image_10, movie_number="DETACH-001", offset_seconds=11
    )
    video = VideoItem.create(title="detach video", cover_image=image_20)

    # 来源媒体已删除的遗留时刻：图片行无 thumbnail 引用，字节为松散单文件。
    orphan_origin = "movies/yy/GONE-001/media/999/thumbnails/30.webp"
    orphan_path = image_root / orphan_origin
    orphan_path.parent.mkdir(parents=True)
    orphan_path.write_bytes(b"orphan-30")
    orphan_image = Image.create(origin=orphan_origin)
    orphan_point = MediaPoint.create(
        image=orphan_image, movie_number="GONE-001", offset_seconds=30
    )

    migration = _load_migration_module(
        "20261008_01_detach_media_point_and_video_cover_images"
    )
    migration.migrate(clean_db)

    # 时刻：共享同图的时刻复用一个新副本，字节拷出，来源缩略图行与包保留。
    detached_a = MediaPoint.get_by_id(point_a.id)
    detached_b = MediaPoint.get_by_id(point_b.id)
    assert detached_a.image_id == detached_b.image_id
    assert detached_a.image.origin.startswith("media_points/")
    assert (image_root / detached_a.image.origin).read_bytes() == b"thumb-10"
    assert Image.get_or_none(Image.id == image_10.id) is not None
    assert Image.get_or_none(Image.id == image_20.id) is not None
    with zipfile.ZipFile(pack_path) as archive:
        assert sorted(archive.namelist()) == ["10.webp", "20.webp"]

    # 视频封面：独立拷贝。
    detached_cover = VideoItem.get_by_id(video.id).cover_image
    assert detached_cover.origin.startswith(f"videos/{video.id}/cover/")
    assert (image_root / detached_cover.origin).read_bytes() == b"thumb-20"

    # 遗留孤儿时刻：旧行删除、松散文件回收，新副本可用。
    detached_orphan = MediaPoint.get_by_id(orphan_point.id)
    assert detached_orphan.image.origin.startswith("media_points/")
    assert Image.get_or_none(Image.id == orphan_image.id) is None
    assert not orphan_path.exists()

    # 幂等：重跑不改变状态。
    reused_image_ids = (
        MediaPoint.get_by_id(point_a.id).image_id,
        MediaPoint.get_by_id(point_b.id).image_id,
        MediaPoint.get_by_id(orphan_point.id).image_id,
        VideoItem.get_by_id(video.id).cover_image_id,
    )
    migration.migrate(clean_db)
    assert (
        MediaPoint.get_by_id(point_a.id).image_id,
        MediaPoint.get_by_id(point_b.id).image_id,
        MediaPoint.get_by_id(orphan_point.id).image_id,
        VideoItem.get_by_id(video.id).cover_image_id,
    ) == reused_image_ids


def test_remove_javdb_identity_migration_drops_fields_and_rewrites_owner(clean_db):
    clean_db.create_tables(TEST_MODELS)
    for column, definition in (
        ("javdb_id", "VARCHAR(64) NULL"),
        ("javdb_type", "INTEGER NOT NULL DEFAULT 0"),
        ("gender_checked_at", "TIMESTAMP NULL"),
        ("gender_next_check_at", "TIMESTAMP NULL"),
        ("subscribed_movies_synced_at", "TIMESTAMP NULL"),
        ("subscribed_movies_full_synced_at", "TIMESTAMP NULL"),
    ):
        clean_db.execute_sql(f"ALTER TABLE actor ADD COLUMN {column} {definition}")
    for column, definition in (
        ("javdb_id", "VARCHAR(64) NULL"),
        ("javdb_next_check_at", "TIMESTAMP NULL"),
        ("interaction_synced_at", "TIMESTAMP NULL"),
    ):
        clean_db.execute_sql(f"ALTER TABLE movie ADD COLUMN {column} {definition}")

    actor = Actor.create(name="保留演员")
    movie = Movie.create(movie_number="KEEP-001", title="保留影片")
    clean_db.execute_sql(
        "UPDATE actor SET javdb_id = %s, javdb_type = 1, "
        "field_owners = %s::jsonb WHERE id = %s",
        ("actor-1", json.dumps({"height_cm": "host:javdb"}), actor.id),
    )
    clean_db.execute_sql(
        "UPDATE movie SET javdb_id = %s, interaction_synced_at = now() WHERE id = %s",
        ("movie-1", movie.id),
    )

    migration = _load_migration_module("20261112_01_remove_javdb_identity")
    migration.migrate(clean_db)
    migration.migrate(clean_db)

    actor_columns = _column_names(clean_db, "actor")
    movie_columns = _column_names(clean_db, "movie")
    assert "javdb_id" not in actor_columns
    assert "javdb_type" not in actor_columns
    assert "gender_checked_at" not in actor_columns
    assert "javdb_id" not in movie_columns
    assert "javdb_next_check_at" not in movie_columns
    assert "interaction_synced_at" not in movie_columns
    assert Actor.get_by_id(actor.id).name == "保留演员"
    assert Actor.get_by_id(actor.id).field_owners == {"height_cm": "host:metadata"}
    assert Movie.get_by_id(movie.id).title == "保留影片"


def test_replace_movie_interactions_migration_backfills_and_drops_legacy_columns(
    clean_db,
):
    clean_db.bind(TEST_MODELS, bind_refs=False, bind_backrefs=False)
    clean_db.create_tables(TEST_MODELS)
    for column, definition in (
        ("score", "DOUBLE PRECISION NOT NULL DEFAULT 0"),
        ("score_number", "INTEGER NOT NULL DEFAULT 0"),
        ("watched_count", "INTEGER NOT NULL DEFAULT 0"),
        ("want_watch_count", "INTEGER NOT NULL DEFAULT 0"),
        ("comment_count", "INTEGER NOT NULL DEFAULT 0"),
    ):
        clean_db.execute_sql(f"ALTER TABLE movie ADD COLUMN {column} {definition}")
    clean_db.execute_sql(
        "CREATE INDEX IF NOT EXISTS movie_score_sort ON movie (score DESC, id DESC)"
    )

    legacy = Movie.create(movie_number="LEGACY-001", title="legacy", heat=1234)
    heat_only = Movie.create(movie_number="HEAT-001", title="heat", heat=9)
    empty = Movie.create(movie_number="EMPTY-001", title="empty", heat=0)
    clean_db.execute_sql(
        """
        UPDATE movie
        SET score = %s, score_number = %s, watched_count = %s,
            want_watch_count = %s, comment_count = %s
        WHERE id = %s
        """,
        (4.6, 120, 456, 78, 9, legacy.id),
    )

    migration = _load_migration_module(
        "20261112_02_replace_movie_interactions_with_stats"
    )
    migration.migrate(clean_db)
    migration.migrate(clean_db)

    movie_columns = _column_names(clean_db, "movie")
    assert not {
        "score",
        "score_number",
        "watched_count",
        "want_watch_count",
        "comment_count",
    } & movie_columns
    assert {
        "interaction_stats",
        "stats_source",
        "stats_updated_at",
        "heat_version",
    } <= movie_columns
    assert "movie_stats_updated_at" in {
        index.name for index in clean_db.get_indexes("movie")
    }
    assert "movie_score_sort" not in {
        index.name for index in clean_db.get_indexes("movie")
    }

    legacy_row = Movie.get_by_id(legacy.id)
    assert legacy_row.interaction_stats == {
        "score": 4.6,
        "score_number": 120,
        "watched_count": 456,
        "want_watch_count": 78,
        "comment_count": 9,
    }
    assert legacy_row.stats_source == "legacy:host"
    assert legacy_row.heat == 1234
    assert legacy_row.heat_version == "host:v6"
    assert legacy_row.stats_updated_at is None

    assert Movie.get_by_id(heat_only.id).stats_source == "legacy:host"
    assert Movie.get_by_id(heat_only.id).heat_version == "host:v6"
    assert Movie.get_by_id(empty.id).interaction_stats is None
    assert Movie.get_by_id(empty.id).stats_source is None
    assert Movie.get_by_id(empty.id).heat_version is None


def test_discovery_exposure_and_creator_indexes_migration_is_idempotent(clean_db):
    clean_db.bind(TEST_MODELS, bind_refs=False, bind_backrefs=False)
    clean_db.create_tables(TEST_MODELS)
    clean_db.execute_sql("DROP TABLE IF EXISTS daily_recommendation_exposure")
    clean_db.execute_sql("DROP INDEX IF EXISTS movie_director_name")
    clean_db.execute_sql("DROP INDEX IF EXISTS movie_maker_name")

    migration = _load_migration_module(
        "20261204_01_add_discovery_exposure_and_creator_indexes"
    )
    migration.migrate(clean_db)
    migration.migrate(clean_db)

    assert clean_db.table_exists("daily_recommendation_exposure")
    exposure_indexes = {
        index.name for index in clean_db.get_indexes("daily_recommendation_exposure")
    }
    assert {
        "daily_recommendation_exposure_movie_id",
        "daily_recommendation_exposure_snapshot_date",
        "daily_recommendation_exposure_movie_id_snapshot_date",
    } <= exposure_indexes
    movie_indexes = {index.name for index in clean_db.get_indexes("movie")}
    assert {"movie_director_name", "movie_maker_name"} <= movie_indexes


def test_strm_export_settings_migration_seeds_singleton_idempotently(clean_db):
    migration = _load_migration_module("20261204_02_add_strm_export_settings")
    migration.migrate(clean_db)

    cursor = clean_db.execute_sql(
        "SELECT enabled, export_root_path, base_url, library_ids, "
        "export_extrafanart, signing_secret, secret_rotated_at "
        "FROM strm_export_settings WHERE id = 1"
    )
    row = cursor.fetchone()
    assert row is not None
    enabled, export_root_path, base_url, library_ids, export_extrafanart, first_secret, rotated_at = row
    assert enabled is False
    assert export_root_path == ""
    assert base_url == ""
    assert library_ids == []
    assert export_extrafanart is False
    assert len(first_secret) >= 32
    assert rotated_at is None

    # 幂等重跑不得覆盖已生成的 signing_secret 或配置值。
    migration.migrate(clean_db)
    second_secret = clean_db.execute_sql(
        "SELECT signing_secret FROM strm_export_settings WHERE id = 1"
    ).fetchone()[0]
    assert second_secret == first_secret


def test_strm_export_nfo_naming_migration_adds_column_with_default_idempotently(clean_db):
    from src.model import StrmExportSettings

    base_migration = _load_migration_module("20261204_02_add_strm_export_settings")
    base_migration.migrate(clean_db)

    nfo_migration = _load_migration_module("20270102_01_add_strm_export_nfo_naming")
    nfo_migration.migrate(clean_db)
    nfo_migration.migrate(clean_db)

    clean_db.bind([StrmExportSettings], bind_refs=False, bind_backrefs=False)
    row = StrmExportSettings.get_by_id(1)
    assert row.nfo_naming == "movie_nfo"


def test_movie_cover_image_search_index_status_migration_is_idempotent(clean_db):
    clean_db.bind(TEST_MODELS, bind_refs=False, bind_backrefs=False)
    clean_db.create_tables(TEST_MODELS)
    clean_db.execute_sql("DROP INDEX IF EXISTS movie_cover_image_search_index_status_id")
    clean_db.execute_sql(
        "ALTER TABLE movie DROP COLUMN IF EXISTS cover_image_search_index_status"
    )

    migration = _load_migration_module(
        "20261205_01_add_movie_cover_image_search_index_status"
    )
    migration.migrate(clean_db)
    migration.migrate(clean_db)

    columns = {col.name for col in clean_db.get_columns("movie")}
    assert "cover_image_search_index_status" in columns
    indexes = {index.name for index in clean_db.get_indexes("movie")}
    assert "movie_cover_image_search_index_status_id" in indexes


def test_write_amplification_indexes_migration_creates_partial_indexes_and_drops_stats_updated_at(
    clean_db,
):
    clean_db.bind(TEST_MODELS, bind_refs=False, bind_backrefs=False)
    clean_db.create_tables(TEST_MODELS)
    clean_db.execute_sql(
        "CREATE INDEX IF NOT EXISTS movie_stats_updated_at ON movie (stats_updated_at)"
    )

    migration = _load_migration_module(
        "20261210_01_optimize_write_amplification_indexes"
    )
    migration.migrate(clean_db)
    migration.migrate(clean_db)

    movie_indexes = {index.name: index.sql for index in clean_db.get_indexes("movie")}
    assert "movie_stats_updated_at" not in movie_indexes
    assert "WHERE" in (movie_indexes["movie_cover_image_search_index_status_id"] or "")

    thumb_indexes = {
        index.name: index.sql for index in clean_db.get_indexes("media_thumbnail")
    }
    assert "WHERE" in (thumb_indexes["mediathumbnail_image_search_index_status_id"] or "")

    plot_indexes = {
        index.name: index.sql for index in clean_db.get_indexes("movie_plot_image")
    }
    assert "WHERE" in (plot_indexes["movieplotimage_image_search_index_status_id"] or "")


def test_download_client_quota_cooldown_migration_is_idempotent(clean_db):
    clean_db.bind(TEST_MODELS, bind_refs=False, bind_backrefs=False)
    clean_db.create_tables(TEST_MODELS)
    _drop_columns(
        clean_db,
        "download_client",
        ("quota_exhausted_until", "quota_exhausted_reason"),
    )

    migration = _load_migration_module("20261210_02_add_download_client_quota_cooldown")
    migration.migrate(clean_db)
    migration.migrate(clean_db)

    assert {"quota_exhausted_until", "quota_exhausted_reason"} <= _column_names(
        clean_db, "download_client"
    )


def test_download_blacklist_resource_key_migration_backfills_and_is_idempotent(clean_db):
    from src.model import DownloadResourceBlacklist

    clean_db.bind(TEST_MODELS, bind_refs=False, bind_backrefs=False)
    clean_db.create_tables(TEST_MODELS)
    # 还原成旧结构：无 resource_key、info_hash 非空且唯一。
    clean_db.execute_sql(
        "DROP INDEX IF EXISTS downloadresourceblacklist_resource_key"
    )
    clean_db.execute_sql(
        "ALTER TABLE download_resource_blacklist DROP COLUMN IF EXISTS resource_key"
    )
    clean_db.execute_sql(
        "DROP INDEX IF EXISTS downloadresourceblacklist_info_hash"
    )
    clean_db.execute_sql(
        "CREATE UNIQUE INDEX downloadresourceblacklist_info_hash "
        "ON download_resource_blacklist (info_hash)"
    )
    clean_db.execute_sql(
        "ALTER TABLE download_resource_blacklist ALTER COLUMN info_hash SET NOT NULL"
    )
    bt_hash = "A" * 40
    for raw_hash in (bt_hash, bt_hash.lower(), ""):
        clean_db.execute_sql(
            "INSERT INTO download_resource_blacklist (created_at, updated_at, info_hash) "
            "VALUES (NOW(), NOW(), %s)",
            (raw_hash,),
        )

    migration = _load_migration_module(
        "20261215_01_add_download_blacklist_resource_key"
    )
    migration.migrate(clean_db)
    migration.migrate(clean_db)

    assert DownloadResourceBlacklist.select().count() == 1
    bt_row = DownloadResourceBlacklist.get(
        DownloadResourceBlacklist.resource_key == f"bt:{bt_hash.lower()}"
    )
    assert bt_row.info_hash == bt_hash.lower()

    # 迁移后允许写入多条 info_hash=NULL 的非 BT 黑名单记录。
    DownloadResourceBlacklist.create(
        resource_key="ed2k:0123456789abcdef0123456789abcdef:1024", info_hash=None
    )
    DownloadResourceBlacklist.create(resource_key="http:deadbeef", info_hash=None)
    assert DownloadResourceBlacklist.select().count() == 3
