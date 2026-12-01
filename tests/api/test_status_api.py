from datetime import datetime, time, timedelta
from types import SimpleNamespace

import pytest

from src.common.runtime_time import runtime_now, utc_now_for_db
from src.model import (
    PLAYLIST_KIND_RECENTLY_PLAYED,
    Actor,
    BackgroundTaskRun,
    DownloadClient,
    DownloadTask,
    Image,
    Media,
    MediaProgress,
    MediaThumbnail,
    Movie,
    Playlist,
    PlaylistMovie,
    VideoItem,
)
from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_REGISTRY,
    StorageSpaceUsage,
)
from src.service.discovery.embedding_client import EmbeddingClientError
from src.service.system import status_service


def _create_movie(movie_number: str, **kwargs):
    return Movie.create(
        movie_number=movie_number,
        title=kwargs.pop("title", movie_number),
        **kwargs,
    )


def _patch_image_search_probes(monkeypatch, *, describe_fn, exists: bool = True):
    class _FakeClient:
        def describe(self):
            return describe_fn()

    class _FakeStore:
        url = "http://qdrant:6333"
        collection_name = "media_thumbnail_vectors"

        def inspect_status(self):
            return {
                "healthy": True,
                "url": self.url,
                "collection_name": self.collection_name,
                "exists": exists,
                "points_count": 12 if exists else None,
                "vector_size": 768 if exists else None,
                "vector_dtype": "float16" if exists else None,
                "collection_status": "green" if exists else None,
                "error": None,
            }

    monkeypatch.setattr(
        "src.service.discovery.image_search_index_service.get_embedding_client",
        lambda: _FakeClient(),
    )
    monkeypatch.setattr(
        "src.service.discovery.image_search_index_service.get_qdrant_thumbnail_store",
        lambda: _FakeStore(),
    )


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/status"),
        ("GET", "/status/announcements"),
        ("GET", "/status/insights"),
        ("GET", "/status/watch-trend"),
        ("GET", "/status/image-search"),
    ],
)
def test_status_endpoints_require_authentication(client, method, path):
    response = getattr(client, method.lower())(path)

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthorized"


def test_status_endpoint_returns_empty_and_aggregated_summary(
    client, auth_headers, make_library, monkeypatch
):
    monkeypatch.setenv(status_service.BACKEND_VERSION_ENV_KEY, "v9.9.9")

    empty = client.get("/status", headers=auth_headers)
    assert empty.status_code == 200
    assert empty.json() == {
        "backend_version": "v9.9.9",
        "actors": {"female_total": 0, "female_subscribed": 0},
        "movies": {"total": 0, "subscribed": 0, "playable": 0},
        "media_files": {"total": 0, "total_size_bytes": 0},
        "media_libraries": {"total": 0},
        "thumbnails": {
            "pending_media": 0,
            "retry_wait_media": 0,
            "terminal_failed_media": 0,
        },
    }

    Actor.create(name="actor-1", gender=1, is_subscribed=True)
    Actor.create(name="actor-2", gender=1, is_subscribed=False)
    Actor.create(name="actor-3", gender=2, is_subscribed=True)
    Actor.create(name="actor-4", gender=0, is_subscribed=True)

    movie_a = _create_movie("ABC-001", is_subscribed=True)
    movie_b = _create_movie("ABC-002", is_subscribed=False)
    movie_c = _create_movie("ABC-003", is_subscribed=True)

    library_main = make_library("Main", provider_key="test")
    library_archive = make_library("Archive", provider_key="test")

    Media.create(movie=movie_a, file_name="a1.mp4", library=library_main, file_size_bytes=100)
    Media.create(movie=movie_a, file_name="a2.mp4", library=library_main, file_size_bytes=200)
    Media.create(movie=movie_b, file_name="b.mp4", library=library_main, valid=False, file_size_bytes=300)
    Media.create(movie=movie_c, file_name="c.mp4", library=library_archive, file_size_bytes=400)

    response = client.get("/status", headers=auth_headers)
    assert response.status_code == 200
    assert response.json() == {
        "backend_version": "v9.9.9",
        "actors": {"female_total": 2, "female_subscribed": 1},
        "movies": {"total": 3, "subscribed": 2, "playable": 2},
        "media_files": {"total": 4, "total_size_bytes": 1000},
        "media_libraries": {"total": 2},
        "thumbnails": {
            "pending_media": 3,
            "retry_wait_media": 0,
            "terminal_failed_media": 0,
        },
    }


def test_status_thumbnail_counts_cover_pending_retry_and_terminal(
    client, auth_headers, make_library
):
    movie = _create_movie("THUMB-001")
    library = make_library("Thumbnail status", provider_key="test")
    now = utc_now_for_db()
    Media.create(
        movie=movie, file_name="pending.mp4", library=library,
        thumbnail_generation_state=Media.THUMBNAIL_STATE_PENDING,
    )
    Media.create(
        movie=movie, file_name="retry-future.mp4", library=library,
        thumbnail_generation_state=Media.THUMBNAIL_STATE_RETRY_WAIT,
        thumbnail_next_retry_at=now + timedelta(days=1),
    )
    Media.create(
        movie=movie, file_name="retry-due.mp4", library=library,
        thumbnail_generation_state=Media.THUMBNAIL_STATE_RETRY_WAIT,
        thumbnail_next_retry_at=now - timedelta(days=1),
    )
    Media.create(
        movie=movie, file_name="terminal.mp4", library=library,
        thumbnail_generation_state=Media.THUMBNAIL_STATE_TERMINAL,
    )
    succeeded = Media.create(
        movie=movie, file_name="succeeded.mp4", library=library,
        thumbnail_generation_state=Media.THUMBNAIL_STATE_SUCCEEDED,
    )
    MediaThumbnail.create(
        media=succeeded, image=Image.create(origin="thumbnails/succeeded.webp"), offset=0
    )

    response = client.get("/status", headers=auth_headers)

    assert response.status_code == 200
    assert response.json()["thumbnails"] == {
        "pending_media": 2,
        "retry_wait_media": 2,
        "terminal_failed_media": 1,
    }


def test_image_search_status_and_reset_endpoints(client, auth_headers, monkeypatch):
    _patch_image_search_probes(
        monkeypatch,
        describe_fn=lambda: SimpleNamespace(
            space_id="siglip2-base", dimension=768, modalities={"image", "text"}
        ),
    )

    healthy = client.get("/status/image-search", headers=auth_headers)
    assert healthy.status_code == 200
    payload = healthy.json()
    assert payload["healthy"] is True
    assert payload["embedding_service"]["space_id"] == "siglip2-base"
    assert payload["embedding_service"]["dimension"] == 768
    assert payload["image_search_vector_store"]["healthy"] is True
    assert payload["indexing"] == {"pending_thumbnails": 0, "failed_thumbnails": 0}
    assert payload["index_space"] == {
        "state": "uninitialized",
        "indexed_space_id": None,
        "current_space_id": "siglip2-base",
        "is_rebuilding": False,
    }

    reset = client.post("/image-search/reset", headers=auth_headers)
    assert reset.status_code == 202
    task_run = BackgroundTaskRun.get_by_id(reset.json()["task_run_id"])
    assert task_run.task_key == "image_search_index"
    assert task_run.params == {"reset": True}
    assert (
        client.get("/status/image-search", headers=auth_headers).json()["index_space"][
            "is_rebuilding"
        ]
        is True
    )

    def _fail_probe():
        raise EmbeddingClientError(503, "image_search_inference_unavailable", "probe failed")

    _patch_image_search_probes(monkeypatch, describe_fn=_fail_probe, exists=False)
    failed = client.get("/status/image-search", headers=auth_headers)
    assert failed.status_code == 200
    failed_payload = failed.json()
    assert failed_payload["healthy"] is False
    assert failed_payload["embedding_service"]["healthy"] is False
    assert failed_payload["embedding_service"]["error"] == "probe failed"
    assert failed_payload["index_space"]["state"] == "unavailable"


def _watched_at(local_date):
    # 测试统一锁定 TZ=UTC（conftest.fixed_runtime_timezone），本地中午即 DB naive UTC 中午。
    return datetime.combine(local_date, time(12, 0))


def test_status_insights_and_watch_trend_endpoints(
    client, auth_headers, make_library, monkeypatch
):
    today = runtime_now().date()

    empty = client.get("/status/insights", headers=auth_headers).json()
    assert empty["download_tasks"]["total"] == 0 and empty["media_libraries"] == []
    trend = client.get("/status/watch-trend?range=7d", headers=auth_headers).json()
    assert [bucket["count"] for bucket in trend["buckets"]] == [0] * 7
    assert (
        client.get("/status/watch-trend?range=all", headers=auth_headers).json()["buckets"]
        == []
    )

    library = make_library("Main", provider_key="test", account_key="space-api-account")
    movie_a = _create_movie("ABC-001")
    movie_b = _create_movie("ABC-002")
    media_a = Media.create(movie=movie_a, library=library, file_name="a.mp4", file_size_bytes=100)
    media_b = Media.create(movie=movie_b, library=library, file_name="b.mp4", file_size_bytes=200)
    # 库容量口径含失效媒体。
    Media.create(movie=movie_b, library=library, file_name="x.mp4", valid=False, file_size_bytes=300)

    download_client = DownloadClient.create(name="qb", library=library, provider_config={})
    for state, import_status in (
        ("queued", "pending"), ("downloading", "running"), ("completed", "running"),
        ("completed", "completed"), ("completed", "failed"), ("completed", "skipped"),
        ("failed", "pending"),
    ):
        DownloadTask.create(
            client=download_client, remote_id=f"{state}/{import_status}",
            name=f"{state}/{import_status}", state=state, import_status=import_status,
        )

    PlaylistMovie.create(playlist=Playlist.create(name="收藏"), movie=movie_a)
    PlaylistMovie.create(
        playlist=Playlist.create(name="最近播放", kind=PLAYLIST_KIND_RECENTLY_PLAYED),
        movie=movie_a,
    )

    def _watch(media, position_seconds, days_ago):
        MediaProgress.create(
            media=media, position_seconds=position_seconds,
            last_watched_at=_watched_at(today - timedelta(days=days_ago)),
        )

    _watch(media_a, 120, 0)
    _watch(Media.create(movie=movie_a, library=library, file_name="a-2.mp4"), 30, 0)
    _watch(media_b, 60, 3)
    _watch(Media.create(movie=movie_b, library=library, file_name="b-40d.mp4"), 60, 40)
    _watch(Media.create(movie=movie_b, library=library, file_name="b-open.mp4"), 0, 0)
    _watch(
        Media.create(
            video_item=VideoItem.create(title="vlog-1"), library=library, file_name="v.mp4"
        ),
        90, 0,
    )

    payload = client.get("/status/insights", headers=auth_headers).json()
    assert payload["download_tasks"] == {
        "downloading": 2, "importing": 1, "imported": 1,
        "import_failed": 1, "skipped": 1, "download_failed": 1, "total": 7,
    }
    assert payload["media_libraries"] == [{
        "library_id": library.id, "name": "Main", "provider_key": "test",
        "file_count": 7, "total_size_bytes": 600,
        "space_total_bytes": None, "space_used_bytes": None, "space_free_bytes": None,
    }]
    assert payload["collections"]["playlists"] == {"count": 1, "item_count": 1}

    storage = SimpleNamespace(
        get_space_usage=lambda: StorageSpaceUsage(
            total_bytes=1000, used_bytes=750, free_bytes=250
        )
    )
    monkeypatch.setattr(MEDIA_PROVIDER_REGISTRY, "storage_for", lambda _handle: storage)
    with_space = client.get("/status/insights", headers=auth_headers).json()["media_libraries"][0]
    assert (
        with_space["space_total_bytes"],
        with_space["space_used_bytes"],
        with_space["space_free_bytes"],
    ) == (1000, 750, 250)

    expected = {(today - timedelta(days=offset)).isoformat(): 0 for offset in range(7)}
    expected[today.isoformat()] = expected[(today - timedelta(days=3)).isoformat()] = 1

    day_trend = client.get("/status/watch-trend?range=7d", headers=auth_headers).json()
    assert day_trend["granularity"] == "day" and day_trend["watched_movie_count"] == 2
    assert {bucket["period"]: bucket["count"] for bucket in day_trend["buckets"]} == expected

    forty_days_ago = today - timedelta(days=40)
    all_trend = client.get("/status/watch-trend?range=all", headers=auth_headers).json()
    assert all_trend["granularity"] == "month" and all_trend["watched_movie_count"] == 2
    assert all_trend["buckets"][0]["period"] == f"{forty_days_ago.year:04d}-{forty_days_ago.month:02d}"
