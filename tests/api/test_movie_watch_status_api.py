"""影片观看状态：进度摘要、列表筛选与手动标记。"""

from datetime import datetime, timedelta

from src.model import (
    Media,
    MediaLibrary,
    MediaProgress,
    Movie,
    PlaylistMovie,
)


def _movie_with_media(
    number: str,
    *,
    library: MediaLibrary,
    duration_seconds: int,
    position_seconds: int | None = None,
) -> tuple[Movie, Media]:
    movie = Movie.create(movie_number=number, title=number)
    media = Media.create(
        movie=movie,
        library=library,
        file_name=f"{number}.mp4",
        duration_seconds=duration_seconds,
    )
    if position_seconds is not None:
        MediaProgress.create(media=media, position_seconds=position_seconds)
    return movie, media


def _numbers(payload: dict) -> set[str]:
    return {item["movie_number"] for item in payload["items"]}


def _item(payload: dict, movie_number: str) -> dict:
    return next(item for item in payload["items"] if item["movie_number"] == movie_number)


def test_list_exposes_watch_progress_status_filters_and_validation(
    client, auth_headers, make_library
):
    library = make_library("watch-status-library")
    # 长片剩 5 分钟：已看；看到一半 / 短片 75%：在看；无进度 / 开场 5 秒：未看。
    _movie_with_media("WATCH-FINISHED", library=library, duration_seconds=7200, position_seconds=6900)
    _movie_with_media("WATCH-WATCHING", library=library, duration_seconds=7200, position_seconds=3600)
    _movie_with_media("WATCH-SHORT", library=library, duration_seconds=1200, position_seconds=900)
    _movie_with_media("WATCH-UNWATCHED", library=library, duration_seconds=7200)
    _movie_with_media("WATCH-OPENING", library=library, duration_seconds=7200, position_seconds=5)

    body = client.get("/movies", headers=auth_headers).json()
    finished = _item(body, "WATCH-FINISHED")["watch_progress"]
    assert finished == {
        **finished,
        "position_seconds": 6900,
        "duration_seconds": 7200,
        "last_watched_at": None,
        "finished": True,
    }
    assert _item(body, "WATCH-WATCHING")["watch_progress"]["finished"] is False
    assert _item(body, "WATCH-UNWATCHED")["watch_progress"] is None

    assert _numbers(
        client.get("/movies", headers=auth_headers, params={"watch_status": "watched"}).json()
    ) == {"WATCH-FINISHED"}
    assert _numbers(
        client.get("/movies", headers=auth_headers, params={"watch_status": "watching"}).json()
    ) == {"WATCH-WATCHING", "WATCH-SHORT"}
    assert _numbers(
        client.get("/movies", headers=auth_headers, params={"watch_status": "unwatched"}).json()
    ) == {"WATCH-UNWATCHED", "WATCH-OPENING"}

    assert (
        client.get("/movies", headers=auth_headers, params={"watch_status": "finished"}).status_code
        == 422
    )


def test_mark_watched_unwatched_and_preconditions(client, auth_headers, make_library):
    library = make_library("watch-mark-library")
    _movie, media = _movie_with_media("MARK-001", library=library, duration_seconds=7200)
    Movie.create(movie_number="MARK-NO-MEDIA", title="no media")
    _movie_with_media("MARK-NO-DURATION", library=library, duration_seconds=0)

    watched = client.put(
        "/movies/MARK-001/watch-state", headers=auth_headers, json={"state": "watched"}
    )
    assert watched.status_code == 200
    assert watched.json() == {"movie_number": "MARK-001", "state": "watched"}
    assert MediaProgress.get(MediaProgress.media == media).position_seconds == 7200
    # 手动标记已看不写入最近播放列表。
    assert PlaylistMovie.select().count() == 0
    assert _numbers(
        client.get("/movies", headers=auth_headers, params={"watch_status": "watched"}).json()
    ) == {"MARK-001"}

    unwatched = client.put(
        "/movies/MARK-001/watch-state", headers=auth_headers, json={"state": "unwatched"}
    )
    assert unwatched.status_code == 200
    assert MediaProgress.get_or_none(MediaProgress.media == media) is None
    assert "MARK-001" in _numbers(
        client.get("/movies", headers=auth_headers, params={"watch_status": "unwatched"}).json()
    )

    no_media = client.put(
        "/movies/MARK-NO-MEDIA/watch-state", headers=auth_headers, json={"state": "watched"}
    )
    assert no_media.status_code == 409
    assert no_media.json()["error"]["code"] == "movie_has_no_media"

    no_duration = client.put(
        "/movies/MARK-NO-DURATION/watch-state", headers=auth_headers, json={"state": "watched"}
    )
    assert no_duration.status_code == 409
    assert no_duration.json()["error"]["code"] == "movie_duration_unavailable"


def test_watch_progress_uses_latest_media_and_movie_level_finished(
    client, auth_headers, make_library
):
    library = make_library("watch-multi-library")
    movie = Movie.create(movie_number="MULTI-001", title="multi")
    older = Media.create(movie=movie, library=library, file_name="multi-older.mp4", duration_seconds=7200)
    newer = Media.create(movie=movie, library=library, file_name="multi-newer.mp4", duration_seconds=7200)
    now = datetime(2026, 1, 2, 3, 4, 5)
    MediaProgress.create(media=older, position_seconds=7000, last_watched_at=now - timedelta(hours=1))
    MediaProgress.create(media=newer, position_seconds=100, last_watched_at=now)

    body = client.get("/movies", headers=auth_headers).json()
    progress = _item(body, "MULTI-001")["watch_progress"]
    # 进度摘要取最近观看媒体；finished 按影片级（任一版本看完即已看）。
    assert progress["media_id"] == newer.id
    assert progress["position_seconds"] == 100
    assert progress["finished"] is True

    assert _numbers(
        client.get("/movies", headers=auth_headers, params={"watch_status": "watched"}).json()
    ) == {"MULTI-001"}
    assert "MULTI-001" not in _numbers(
        client.get("/movies", headers=auth_headers, params={"watch_status": "watching"}).json()
    )
