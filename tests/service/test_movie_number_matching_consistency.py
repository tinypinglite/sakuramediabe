"""番号匹配跨模块一致性回归测试（零改表方案）。"""

from __future__ import annotations

import peewee
import pytest

from src.common.movie_numbers import normalize_movie_number
from src.model import (
    LIBRARY_CONTENT_KIND_JAV,
    LIBRARY_MODE_EXTERNAL_SCAN,
    PLAYLIST_KIND_CUSTOM,
    DownloadClient,
    DownloadSubmissionRecord,
    DownloadTask,
    Indexer,
    IndexerDownloadClient,
    Media,
    MediaClip,
    MediaLibrary,
    Movie,
    Playlist,
)
from src.plugins.provider_protocol import RemoteDownloadTask
from src.schema.catalog.movies import (
    MovieBlacklistBatchRequest,
    MovieCollectionMarkType,
)
from src.schema.transfers.downloads import DownloadRequestCreateRequest
from src.service.catalog import (
    movie_image_service,
    movie_service,
    movie_subscription_service,
    movie_subtitle_service,
)
from src.service.collections import playlist_service
from src.service.helpers import (
    active_download_task_exists_expression,
    find_movie_by_number,
    sql_movie_number_matches_expression,
    sql_normalized_movie_number,
)
from src.service.playback import (
    media_clip_service,
    media_service,
    unmatched_media_service,
)
from src.service.transfers.downloads import (
    auto_download_service,
    request_service,
    resource_library_service,
    task_service,
)
from src.service.transfers.imports.import_service import (
    _sync_download_task_movie_number,
)


@pytest.mark.parametrize(
    "raw_number",
    [
        "FC2-PPV-5006412",
        "FC2-5006412",
        "FC2PPV-5006412",
        "FC2_PPV_5006412",
        "FC2_5006412",
        "FC2 5006412",
        "fc2.ppv.5006412",
        "072625_001",
        "072625-001",
        "\t072625_001\t",
        "\tFC2-PPV-5006412\r\n",
        "\u3000FC2-5006412\u3000",
        "SSNI_001",
        "ssni-001",
        "  abc-123 ",
        "n0646",
        "259LUXU-077",
        "3D-MCB3DBD-25",
        "IBW-478z",
        "PPV-123",
        "",
        None,
    ],
)
def test_sql_normalized_movie_number_matches_python_exactly(test_db, raw_number):
    # 直接传 SQL 常量，绕过 Movie.save().strip()，验证真实前后空白/制表符/NULL 行为。
    val_expr = peewee.Cast(peewee.Value(raw_number), "TEXT")
    (sql_value,) = (
        test_db.execute(
            peewee.Select(columns=[sql_normalized_movie_number(val_expr)])
        ).fetchone()
    )
    assert sql_value == normalize_movie_number(raw_number)


def test_sql_movie_number_matches_and_download_subquery_exclude_null_and_empty(test_db):
    _library, client, _indexer = _seed_download_infra()
    null_text = peewee.Cast(peewee.Value(None), "TEXT")
    empty_text = peewee.Cast(peewee.Value(""), "TEXT")
    spaces_text = peewee.Cast(peewee.Value("   "), "TEXT")

    for left, right in (
        (null_text, empty_text),
        (null_text, null_text),
        (spaces_text, null_text),
        (empty_text, empty_text),
    ):
        (matched,) = test_db.execute(
            peewee.Select(columns=[sql_movie_number_matches_expression(left, right)])
        ).fetchone()
        assert matched is False

    # 普通视频任务（DownloadTask.movie IS NULL）绝不能匹配空番号影片。
    blank_movie = Movie.create(movie_number="", title="blank", is_subscribed=True)
    DownloadTask.create(
        client=client,
        movie=None,
        media_kind="video",
        remote_id="9" * 40,
        name="ordinary-video",
        state="downloading",
        import_status="pending",
    )
    counts = movie_subscription_service.count_by_status()
    assert counts.downloading == 0
    assert counts.pending == 1
    assert blank_movie.id in auto_download_service._select_candidate_ids()

    # 确认相关 EXISTS 子查询不在内层 DownloadTask.movie 上套函数，以便走 download_task_movie_number 索引。
    sql_text, _params = (
        Movie.select(Movie.id)
        .where(active_download_task_exists_expression())
        .sql()
    )
    assert 'BTRIM(COALESCE("t2"."movie_number"' not in sql_text
    assert '"t2"."movie_number" IN (' in sql_text


def _seed_download_infra() -> tuple[MediaLibrary, DownloadClient, Indexer]:
    library = MediaLibrary.create(
        name="fc2-lib", provider_key="local", provider_config={}
    )
    client = DownloadClient.create(
        name="fc2-client", library=library, provider_config={}
    )
    indexer = Indexer.create(
        name="fc2-indexer", url="http://fc2-indexer/api", kind="bt"
    )
    IndexerDownloadClient.create(indexer=indexer, download_client=client)
    return library, client, indexer


def test_resource_library_and_task_list_match_drifted_fc2_movie_number(test_db):
    library, client, indexer = _seed_download_infra()
    movie = Movie.create(movie_number="FC2-PPV-5006412", title="FC2 完整标题")
    Media.create(
        movie=movie.movie_number,
        library=library,
        file_name="FC2-PPV-5006412.mp4",
        valid=True,
    )
    task = DownloadTask.create(
        client=client,
        movie="FC2-5006412",
        remote_id="a" * 40,
        name="FC2-5006412",
        state="completed",
        import_status="succeeded",
    )
    record = DownloadSubmissionRecord.create(
        client_id=client.id,
        task_id=task.id,
        movie_number="FC2-5006412",
        indexer_name=indexer.name,
        title="FC2-5006412 1080p",
        source_uri=f"magnet:?xt=urn:btih:{'a' * 40}",
        info_hash="a" * 40,
        source_kind="magnet",
        resource_key=f"bt:{'a' * 40}",
        state="submitted",
    )

    page = resource_library_service.list_resources(search="FC2-PPV-5006412")
    assert page.total == 1
    assert page.items[0].availability == "available"
    assert page.items[0].available_library_names == ["fc2-lib"]
    assert page.items[0].movie_title == "FC2 完整标题"
    assert resource_library_service._has_valid_media_for_record(record) is True

    # 漂移活跃任务同样应识别为 availability="downloading"。
    Movie.create(movie_number="FC2-PPV-5006419", title="FC2 下载中")
    active_task = DownloadTask.create(
        client=client,
        movie="FC2-PPV-5006419",
        remote_id="f" * 40,
        name="FC2-PPV-5006419",
        state="downloading",
        import_status="pending",
    )
    DownloadSubmissionRecord.create(
        client_id=client.id,
        task_id=active_task.id,
        movie_number="FC2-5006419",
        indexer_name=indexer.name,
        title="FC2-5006419 1080p",
        source_uri=f"magnet:?xt=urn:btih:{'f' * 40}",
        info_hash="f" * 40,
        source_kind="magnet",
        resource_key=f"bt:{'f' * 40}",
        state="submitted",
    )
    downloading_page = resource_library_service.list_resources(search="5006419")
    assert downloading_page.total == 1
    assert downloading_page.items[0].availability == "downloading"
    assert downloading_page.items[0].movie_title == "FC2 下载中"

    tasks_page = task_service.list_tasks(movie_number="FC2-PPV-5006412")
    assert tasks_page.total == 1
    assert tasks_page.items[0].id == task.id
    assert tasks_page.items[0].movie_title == "FC2 完整标题"


def test_auto_download_and_subscription_status_recognize_drifted_fc2_task(test_db):
    _library, client, _indexer = _seed_download_infra()
    movie = Movie.create(
        movie_number="FC2-PPV-5006412",
        title="FC2 订阅片",
        is_subscribed=True,
    )
    DownloadTask.create(
        client=client,
        movie="FC2-5006412",
        remote_id="b" * 40,
        name="FC2-5006412",
        state="downloading",
        import_status="pending",
    )
    DownloadTask.create(
        client=client,
        movie="FC2-5006412",
        remote_id="c" * 40,
        name="FC2-5006412-old",
        state="failed",
        import_status="pending",
    )

    assert movie.id not in auto_download_service._select_candidate_ids()
    counts = movie_subscription_service.count_by_status()
    assert counts.downloading == 1
    assert counts.pending == 0

    for keyword in ("FC2-5006412", "PPV-5006412"):
        subs = movie_subscription_service.list_subscriptions(search=keyword)
        assert subs.total == 1
        assert subs.items[0].movie_number == "FC2-PPV-5006412"
        assert subs.items[0].status == "downloading"
        assert subs.items[0].import_status == "pending"
        assert subs.items[0].dead_download_task_count == 1


def test_create_request_aligns_movie_number_and_clears_replacement_pending(
    test_db, monkeypatch
):
    _library, client, indexer = _seed_download_infra()
    movie = Movie.create(
        movie_number="FC2-PPV-5006412",
        title="FC2 补库",
        media_replacement_pending=True,
    )

    class _FakeProvider:
        def submit(self, *, submission):
            return RemoteDownloadTask(
                remote_id="d" * 40,
                name=submission.display_name,
                state="queued",
                progress=0.0,
                completed_source_ref=None,
            )

    monkeypatch.setattr(request_service, "download_provider", lambda _c: _FakeProvider())
    monkeypatch.setattr(
        request_service, "ensure_client_supports_source_kind", lambda _c, _k: None
    )

    response = request_service.create_request(
        DownloadRequestCreateRequest(
            client_id=client.id,
            movie_number="FC2-5006412",
            candidate={
                "source_uri": f"magnet:?xt=urn:btih:{'d' * 40}",
                "indexer_name": indexer.name,
                "title": "FC2-5006412 1080p",
                "size_bytes": 1024,
                "seeders": 10,
            },
        )
    )
    assert response.created is True
    assert response.task.movie_number == "FC2-PPV-5006412"
    assert DownloadSubmissionRecord.get().movie_number == "FC2-PPV-5006412"
    assert Movie.get_by_id(movie.id).media_replacement_pending is False


def test_import_backsyncs_drifted_and_null_download_task_movie_number(test_db):
    _library, client, indexer = _seed_download_infra()
    drifted_task = DownloadTask.create(
        client=client,
        movie="FC2-5006412",
        remote_id="e" * 40,
        name="FC2-5006412",
        state="completed",
        import_status="running",
    )
    drifted_record = DownloadSubmissionRecord.create(
        client_id=client.id,
        task_id=drifted_task.id,
        movie_number="FC2-5006412",
        indexer_name=indexer.name,
        title="FC2-5006412",
        source_uri=f"magnet:?xt=urn:btih:{'e' * 40}",
        info_hash="e" * 40,
        source_kind="magnet",
        resource_key=f"bt:{'e' * 40}",
        state="submitted",
    )
    null_task = DownloadTask.create(
        client=client,
        movie=None,
        remote_id="1" * 40,
        name="FC2-null",
        state="completed",
        import_status="running",
    )

    _sync_download_task_movie_number(drifted_task.id, "FC2-PPV-5006412")
    _sync_download_task_movie_number(null_task.id, "FC2-PPV-5006412")

    assert DownloadTask.get_by_id(drifted_task.id).movie == "FC2-PPV-5006412"
    assert (
        DownloadSubmissionRecord.get_by_id(drifted_record.id).movie_number
        == "FC2-PPV-5006412"
    )
    assert DownloadTask.get_by_id(null_task.id).movie == "FC2-PPV-5006412"


def test_catalog_batch_unmatched_and_numeric_separator_isolation(test_db):
    scan_library = MediaLibrary.create(
        name="scan-lib",
        provider_key="local",
        provider_config={},
        library_mode=LIBRARY_MODE_EXTERNAL_SCAN,
        content_kind=LIBRARY_CONTENT_KIND_JAV,
    )
    movie = Movie.create(movie_number="FC2-PPV-5006412", title="FC2 别名测试")
    pondo = Movie.create(movie_number="072625_001", title="一本道")
    carib = Movie.create(movie_number="072625-001", title="加勒比")

    Media.create(
        movie=movie.movie_number,
        library=scan_library,
        file_name="FC2-PPV-5006412.mp4",
        valid=False,
    )
    Media.create(
        movie=None,
        library=scan_library,
        file_name="FC2-5006412.mp4",
        relative_path="FC2-5006412.mp4",
        match_status=Media.MATCH_STATUS_UNMATCHED,
        parsed_movie_number="FC2-5006412",
        valid=True,
    )
    MediaClip.create(
        movie_number=movie.movie_number,
        title="clip",
        file_path="clips/1.mp4",
        file_size_bytes=1024,
        start_offset_seconds=0,
        end_offset_seconds=10,
        duration_seconds=10,
    )
    playlist = Playlist.create(name="fav-alias", kind=PLAYLIST_KIND_CUSTOM)

    # 单条 & 批量接口均支持 FC2 别名。
    assert movie_service.get_movie_detail("FC2-5006412").movie_number == "FC2-PPV-5006412"
    assert (
        movie_subtitle_service.get_movie_subtitles("FC2-5006412").movie_number
        == "FC2-PPV-5006412"
    )
    sub_batch = movie_subscription_service.batch_set_subscription(["FC2-5006412"])
    assert sub_batch.updated_count == 1
    assert Movie.get_by_id(movie.id).is_subscribed is True

    mark_resp = movie_service.mark_movie_collection_type(
        ["FC2-5006412"], MovieCollectionMarkType.COLLECTION
    )
    assert mark_resp.updated_count == 1
    assert Movie.get_by_id(movie.id).is_collection is True

    movie_service.set_blacklisted(
        MovieBlacklistBatchRequest(movie_numbers=["072625_001"]), blacklisted=True
    )
    assert Movie.get_by_id(pondo.id).is_blacklisted is True
    assert Movie.get_by_id(carib.id).is_blacklisted is False

    playlist_service.add_movie_to_playlist(playlist.id, "FC2-5006412")
    batch = playlist_service.add_movies_to_playlist(playlist.id, ["fc2-5006412"])
    assert batch.updated_count == 1
    assert batch.skipped_count == 0

    assert media_clip_service.list_media_clips(movie_number="FC2-5006412").total == 1
    assert media_service.list_invalid_media(search="FC2-5006412").total == 1
    assert media_service.list_invalid_media(search="PPV-5006412").total == 1
    assert (
        unmatched_media_service.list_unmatched(
            scan_library.id, search="FC2-PPV-5006412"
        ).total
        == 1
    )

    assert movie_image_service.should_skip_thin_cover_crop("FC2PPV-5006412") is True
    assert movie_image_service.should_skip_thin_cover_crop("FC2_5006412") is True

    # 存量双形态并存时 find_movie_by_number 严格优先精确匹配。
    exact_compact = Movie.create(movie_number="FC2-5006412", title="compact")
    assert find_movie_by_number("FC2-PPV-5006412").id == movie.id
    assert find_movie_by_number("FC2-5006412").id == exact_compact.id
    assert find_movie_by_number("072625_001").id == pondo.id
    assert find_movie_by_number("072625-001").id == carib.id
