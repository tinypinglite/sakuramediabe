from datetime import date, datetime

import pytest

from src.config.config import settings
from src.model import (
    PLAYLIST_KIND_FAVORITES,
    Actor,
    Image,
    Media,
    Movie,
    MovieActor,
    MovieSeries,
    MovieTag,
    Playlist,
    PlaylistMovie,
    Tag,
)
from src.service.discovery import daily_recommendation_service, roam_service


@pytest.fixture(autouse=True)
def _clear_roam_cache():
    roam_service.clear_era_heat_band_cache()
    yield
    roam_service.clear_era_heat_band_cache()


def _seed_api_movies(make_library):
    library = make_library("api-roam-lib")
    favorites = Playlist.create(kind=PLAYLIST_KIND_FAVORITES, name="收藏")
    series = MovieSeries.create(name="API系列")
    tag = Tag.create(name="剧情")
    cover = Image.create(origin="api/cover.jpg")

    seed_movie = Movie.create(
        movie_number="API-SEED-1",
        title="seed",
        series=series,
        director_name="API导演",
        maker_name="API厂商",
        release_date=datetime(2024, 5, 1),
        heat=80,
        cover_image=cover,
    )
    PlaylistMovie.create(playlist=favorites, movie=seed_movie)
    MovieTag.create(movie=seed_movie, tag=tag)

    for i in range(8):
        actress = Actor.create(name=f"API女优-{i}", gender=1)
        movie = Movie.create(
            movie_number=f"API-ROAM-{i:02d}",
            title=f"Roam {i}",
            series=series,
            director_name="API导演",
            maker_name="API厂商",
            release_date=datetime(2022, 6, 1),
            heat=50 + i * 10,
            cover_image=cover,
        )
        MovieActor.create(movie=movie, actor=actress)
        MovieTag.create(movie=movie, tag=tag)
        if i < 4:
            Media.create(
                movie=movie,
                library=library,
                file_name=f"roam-{i}.mp4",
                valid=True,
            )


def test_roam_endpoint_requires_authentication(client):
    assert client.post("/discovery/roam", json={}).status_code == 401


def test_roam_endpoint_contract(
    client, auth_headers, make_library, monkeypatch
):
    monkeypatch.setattr(settings.qdrant, "enabled", False)
    _seed_api_movies(make_library)

    all_resp = client.post(
        "/discovery/roam",
        headers=auth_headers,
        json={"scope": "all", "limit": 6, "seed": 123},
    )
    assert all_resp.status_code == 200, all_resp.text
    all_body = all_resp.json()
    assert all_body["seed"] == 123
    assert all_body["scope"] == "all"
    assert len(all_body["items"]) == 6
    assert all_body["has_more"] is True
    assert all(item["source_type"] for item in all_body["items"])
    assert all("reason_label" not in item for item in all_body["items"])

    playable_resp = client.post(
        "/discovery/roam",
        headers=auth_headers,
        json={"scope": "playable", "limit": 6, "seed": 123},
    )
    assert playable_resp.status_code == 200, playable_resp.text
    playable_body = playable_resp.json()
    assert playable_body["scope"] == "playable"
    assert playable_body["items"]
    assert all(item["can_play"] is True for item in playable_body["items"])
    assert any(
        item["source_type"] == roam_service.SOURCE_DUSTY_LIBRARY
        for item in playable_body["items"]
    )
    assert playable_body["has_more"] is False


def test_daily_recommendations_api_localizes_reason_texts(
    client, auth_headers, make_library, monkeypatch
):
    monkeypatch.setattr(settings.qdrant, "enabled", False)
    _seed_api_movies(make_library)
    daily_recommendation_service.generate_latest_snapshot(
        target_date=date(2026, 12, 4),
        limit=10,
    )

    zh_resp = client.get(
        "/daily-recommendations",
        headers={**auth_headers, "Accept-Language": "zh-CN"},
    )
    en_resp = client.get(
        "/daily-recommendations",
        headers={**auth_headers, "Accept-Language": "en"},
    )
    assert zh_resp.status_code == 200
    assert en_resp.status_code == 200

    zh_item = next(
        item
        for item in zh_resp.json()["items"]
        if item["movie_number"].startswith("API-ROAM-")
    )
    en_item = next(
        item
        for item in en_resp.json()["items"]
        if item["movie_number"] == zh_item["movie_number"]
    )
    assert "tag_affinity" in zh_item["reason_codes"]
    assert "符合你偏好的标签" in zh_item["reason_texts"]
    assert "Matches your favorite tags" in en_item["reason_texts"]
