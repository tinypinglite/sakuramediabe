"""播放列表批量加入影片接口的 HTTP 契约测试。"""

import pytest

from src.model import (
    PLAYLIST_KIND_RECENTLY_PLAYED,
    Movie,
    Playlist,
    PlaylistMovie,
)


def test_batch_add_movies_is_idempotent_and_skips_missing(client, auth_headers):
    playlist = Playlist.create(name="批量片单")
    first = Movie.create(movie_number="BATCH-001", title="BATCH-001")
    second = Movie.create(movie_number="BATCH-002", title="BATCH-002")

    response = client.post(
        f"/playlists/{playlist.id}/movies",
        headers=auth_headers,
        json={"movie_numbers": [first.movie_number, "BATCH-MISSING", second.movie_number]},
    )

    assert response.status_code == 200
    assert response.json() == {
        "requested_count": 3,
        "updated_count": 2,
        "skipped_count": 1,
        "skipped": [{"movie_number": "BATCH-MISSING", "reason": "movie_not_found"}],
    }
    assert PlaylistMovie.select().where(PlaylistMovie.playlist == playlist).count() == 2

    repeated = client.post(
        f"/playlists/{playlist.id}/movies",
        headers=auth_headers,
        json={"movie_numbers": [first.movie_number, second.movie_number]},
    )
    assert repeated.status_code == 200 and repeated.json()["updated_count"] == 2
    assert PlaylistMovie.select().where(PlaylistMovie.playlist == playlist).count() == 2


def test_batch_add_movies_rejects_recently_played(client, auth_headers):
    recently_played = Playlist.create(kind=PLAYLIST_KIND_RECENTLY_PLAYED, name="最近播放")

    response = client.post(
        f"/playlists/{recently_played.id}/movies",
        headers=auth_headers,
        json={"movie_numbers": ["BATCH-RECENT-001"]},
    )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "playlist_managed_by_system"


@pytest.mark.parametrize(
    "movie_numbers",
    [
        [],
        [""],
        ["BATCH-001", "BATCH-001"],
        [f"BATCH-LIMIT-{index:04d}" for index in range(1, 1002)],
    ],
)
def test_batch_add_movies_rejects_invalid_numbers(client, auth_headers, movie_numbers):
    playlist = Playlist.create(name="非法批量片单")

    response = client.post(
        f"/playlists/{playlist.id}/movies",
        headers=auth_headers,
        json={"movie_numbers": movie_numbers},
    )

    assert response.status_code == 422
