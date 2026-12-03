from datetime import date, datetime

import pytest
from peewee import IntegrityError, ProgrammingError

from src.model import (
    PLAYLIST_KIND_FAVORITES,
    PLAYLIST_KIND_RECENTLY_PLAYED,
    BackgroundTaskRun,
    DailyRecommendationExposure,
    DailyRecommendationItem,
    DownloadClient,
    DownloadSelectionPolicy,
    Image,
    IndexerDownloadClient,
    Media,
    MediaLibrary,
    MediaMediaTag,
    MediaTag,
    MediaThumbnail,
    MomentRecommendation,
    Movie,
    MovieSeries,
    Playlist,
    SchemaMigration,
    StrmExportSettings,
    SystemNotification,
    User,
    VideoCollection,
    VideoCollectionItem,
    VideoItem,
)
from src.start.initdb import create_tables, init_system_playlists, init_user
from tests.conftest import TEST_MODELS


def _create_movie_table_missing_title_zh(clean_db):
    clean_db.execute_sql(
        """
        CREATE TABLE movie (
            id SERIAL PRIMARY KEY,
            created_at TIMESTAMP NOT NULL,
            updated_at TIMESTAMP NOT NULL,
            javdb_id VARCHAR(64) NOT NULL UNIQUE,
            movie_number VARCHAR(255) NOT NULL UNIQUE,
            title TEXT NOT NULL,
            release_date TIMESTAMP NULL,
            duration_minutes INTEGER NOT NULL DEFAULT 0,
            score DOUBLE PRECISION NOT NULL DEFAULT 0,
            score_number INTEGER NOT NULL DEFAULT 0,
            watched_count INTEGER NOT NULL DEFAULT 0,
            cover_image_id INTEGER NULL,
            thin_cover_image_id INTEGER NULL,
            summary TEXT NOT NULL DEFAULT '',
            series_name VARCHAR(255) NULL,
            maker_name VARCHAR(255) NULL,
            director_name VARCHAR(255) NULL,
            want_watch_count INTEGER NOT NULL DEFAULT 0,
            comment_count INTEGER NOT NULL DEFAULT 0,
            heat INTEGER NOT NULL DEFAULT 0,
            is_collection BOOLEAN NOT NULL DEFAULT FALSE,
            is_collection_overridden BOOLEAN NOT NULL DEFAULT FALSE,
            is_subscribed BOOLEAN NOT NULL DEFAULT FALSE,
            subscribed_at TIMESTAMP NULL,
            "desc" TEXT NOT NULL DEFAULT '',
            desc_zh TEXT NOT NULL DEFAULT '',
            extra TEXT NULL
        )
        """
    )


def _column_names(database, table_name: str) -> set[str]:
    return {column.name for column in database.get_columns(table_name)}


def _column_is_nullable(database, table_name: str, column_name: str) -> bool:
    for column in database.get_columns(table_name):
        if column.name == column_name:
            return column.null
    raise AssertionError(f"column not found: {table_name}.{column_name}")


def test_create_tables_initializes_schema_defaults_indexes_and_constraints(clean_db):
    clean_db.bind(TEST_MODELS, bind_refs=False, bind_backrefs=False)
    database = create_tables()
    if database.is_closed():
        database.connect()

    for model in (
        User, MovieSeries, DailyRecommendationItem, DailyRecommendationExposure, Playlist,
        BackgroundTaskRun, SchemaMigration, StrmExportSettings, SystemNotification,
        DownloadSelectionPolicy,
        MediaTag, MediaMediaTag, VideoItem, VideoCollection, VideoCollectionItem,
        IndexerDownloadClient,
    ):
        assert model.table_exists(), f"missing table for {model.__name__}"
    for removed in ("resource_task_state", "resource_task_attempt", "system_event", "subtitle_import_job"):
        assert not database.table_exists(removed)

    policy = DownloadSelectionPolicy.get_by_id(1)
    assert policy.version == 1
    assert policy.rules["ranking"] == ["size_desc", "seeders_desc", "published_at_desc"]

    strm_settings = StrmExportSettings.get_by_id(1)
    assert strm_settings.enabled is False
    assert strm_settings.library_ids == []
    assert len(strm_settings.signing_secret) >= 32
    with pytest.raises(IntegrityError):
        StrmExportSettings.create(id=2)

    # Movie 字段主权 JSONB / BIGINT 服务端默认值、解耦 Media 与 provider-neutral 列
    movie_cols = {c.name: c for c in database.get_columns("movie")}
    assert movie_cols["field_owners"].data_type == "jsonb"
    assert movie_cols["field_owners"].default == "'{}'::jsonb"
    assert movie_cols["mutation_revision"].data_type == "bigint"
    assert movie_cols["mutation_revision"].default == "0"
    assert not {"interaction_synced_at", "is_collection_overridden"} & set(movie_cols)
    assert "series" in Movie._meta.fields and "series_name" not in Movie._meta.fields

    media_cols = _column_names(database, "media")
    assert {"video_item_id", "library_id", "storage_ref", "file_name"} <= media_cols
    assert not {"path", "backend_locator", "storage_mode"} & media_cols
    assert _column_is_nullable(database, "media", "movie_number") is True
    assert _column_is_nullable(database, "indexer", "api_key") is True
    assert not {"backend", "backend_config"} & _column_names(database, "media_library")
    assert not {"kind", "base_url", "media_library_id"} & _column_names(database, "download_client")
    assert not {"info_hash", "save_path", "raw_state"} & _column_names(database, "download_task")

    # 函数/前缀/部分索引与队列/通知索引
    assert any(
        tuple(idx.columns) == ("dedupe_key",) and idx.unique
        for idx in database.get_indexes("system_notification")
    )
    assert ("state", "scheduled_at") in {
        tuple(idx.columns) for idx in database.get_indexes("background_task_run")
    }
    for index_name in (
        "movie_movie_number_upper",
        "image_origin_pattern",
        "movie_director_name",
        "movie_maker_name",
    ):
        assert database.execute_sql(
            "SELECT 1 FROM pg_indexes WHERE indexname = %s AND schemaname = current_schema()",
            (index_name,),
        ).fetchone() is not None
    subscribed_def = database.execute_sql(
        "SELECT indexdef FROM pg_indexes WHERE indexname = 'movie_subscribed_active'"
        " AND schemaname = current_schema()"
    ).fetchone()[0]
    assert "WHERE" in subscribed_def and "is_subscribed" in subscribed_def
    assert "is_blacklisted = false" in subscribed_def

    # 裸 INSERT 下 completed_source_ref 默认 NULL
    library = MediaLibrary.create(name="initdb-lib", provider_key="demo", provider_config={})
    dl_client = DownloadClient.create(name="initdb-qb", library=library, provider_config={})
    database.execute_sql(
        "INSERT INTO download_task"
        " (created_at, updated_at, client_id, remote_id, name, progress, state, import_status)"
        " VALUES (now(), now(), %s, 'initdb-snapshot', 'ABP-001', 0, 'queued', 'pending')",
        (dl_client.id,),
    )
    assert database.execute_sql(
        "SELECT completed_source_ref FROM download_task WHERE remote_id = 'initdb-snapshot'"
    ).fetchone() == (None,)

    # DB 唯一约束：每日推荐、时刻推荐、后台任务互斥键
    m1 = Movie.create(movie_number="ABP-001", title="Movie 1")
    m2 = Movie.create(movie_number="ABP-002", title="Movie 2")
    day, ts = date(2026, 5, 8), datetime(2026, 5, 8, 5, 0, 0)
    DailyRecommendationItem.create(snapshot_date=day, movie=m1, rank=1, generated_at=ts)
    with pytest.raises(IntegrityError):
        DailyRecommendationItem.create(snapshot_date=day, movie=m2, rank=1, generated_at=ts)
    with pytest.raises(IntegrityError):
        DailyRecommendationItem.create(snapshot_date=day, movie=m1, rank=2, generated_at=ts)

    med1 = Media.create(movie=m1, library=library, storage_ref={"id": "m1"}, file_name="m1.mp4")
    med2 = Media.create(movie=m2, library=library, storage_ref={"id": "m2"}, file_name="m2.mp4")
    t1 = MediaThumbnail.create(media=med1, image=Image.create(origin="a.webp"), offset=120)
    t2 = MediaThumbnail.create(media=med2, image=Image.create(origin="b.webp"), offset=240)
    rec = {"score": 0.8, "strategy": "popular", "reason": "热门", "generated_at": ts}
    MomentRecommendation.create(rank=1, movie=m1, media=med1, thumbnail=t1, offset_seconds=120, **rec)
    with pytest.raises(IntegrityError):
        MomentRecommendation.create(rank=1, movie=m2, media=med2, thumbnail=t2, offset_seconds=240, **rec)
    with pytest.raises(IntegrityError):
        MomentRecommendation.create(rank=2, movie=m1, media=med1, thumbnail=t1, offset_seconds=120, **rec)

    BackgroundTaskRun.create(
        task_key="movie_stats_sync", task_name="sync", trigger_type="scheduled", mutex_key="aps:sync"
    )
    with pytest.raises(IntegrityError):
        BackgroundTaskRun.create(
            task_key="movie_stats_sync", task_name="sync", trigger_type="manual", mutex_key="aps:sync"
        )


def test_create_tables_does_not_patch_existing_legacy_movie_schema(clean_db):
    _create_movie_table_missing_title_zh(clean_db)

    # 生产链路是先 migrate 再 initdb；老 schema 直接跑 create_tables 必须失败且不悄悄补列。
    with pytest.raises(ProgrammingError):
        create_tables()

    movie_columns = _column_names(clean_db, "movie")
    assert {"maker_name", "director_name", "desc", "desc_zh", "is_collection_overridden"} <= movie_columns
    assert not {"title_zh", "series_id"} & movie_columns


def test_init_user_creates_single_account_once(test_db, monkeypatch):
    monkeypatch.setattr("src.start.initdb.settings.auth.username", "account")
    monkeypatch.setattr("src.start.initdb.settings.auth.password", "account")

    assert init_user() is True
    assert init_user() is False
    assert User.get(User.username == "account").username == "account"
    assert "role" not in User._meta.fields
    assert User.select().count() == 1


def test_init_system_playlists_creates_and_handles_legacy_and_collisions(test_db):
    assert init_system_playlists() is True
    assert init_system_playlists() is False
    assert {p.kind for p in Playlist.select()} == {
        PLAYLIST_KIND_FAVORITES,
        PLAYLIST_KIND_RECENTLY_PLAYED,
    }
    assert Playlist.get(Playlist.kind == PLAYLIST_KIND_FAVORITES).name == "收藏"
    assert Playlist.get(Playlist.kind == PLAYLIST_KIND_RECENTLY_PLAYED).name == "最近播放"

    # 老库缺少收藏且用户已有同名“收藏”列表：补建系统列表并追加序号，不覆盖用户数据。
    Playlist.delete().where(Playlist.kind == PLAYLIST_KIND_FAVORITES).execute()
    user_playlist = Playlist.create(name="收藏")

    assert init_system_playlists() is True
    favorites = Playlist.get(Playlist.kind == PLAYLIST_KIND_FAVORITES)
    assert Playlist.get_by_id(user_playlist.id).name == "收藏"
    assert favorites.name == "收藏 2"
    assert favorites.description == "手动收藏的影片列表"
