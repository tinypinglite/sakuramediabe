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


def test_roam_endpoints_require_authentication(client):
    assert client.post("/discovery/roam", json={}).status_code == 401
    assert (
        client.post(
            "/discovery/roam/shelf",
            json={"shelf_type": "blind_box"},
        ).status_code
        == 401
    )


def test_roam_and_shelf_endpoints_contract_and_i18n(
    client, auth_headers, make_library, monkeypatch
):
    monkeypatch.setattr(settings.qdrant, "enabled", False)
    _seed_api_movies(make_library)

    zh_resp = client.post(
        "/discovery/roam",
        headers={**auth_headers, "Accept-Language": "zh-CN"},
        json={
            "scope": "all",
            "exclude_watched": True,
            "prefer_new_faces": True,
            "shelf_count": 4,
            "items_per_shelf": 4,
            "seed": 123,
        },
    )
    assert zh_resp.status_code == 200, zh_resp.text
    zh_body = zh_resp.json()
    assert zh_body["seed"] == 123
    assert zh_body["scope"] == "all"
    assert zh_body["exclude_watched"] is True
    assert zh_body["prefer_new_faces"] is True
    assert zh_body["shelves"]

    en_resp = client.post(
        "/discovery/roam",
        headers={**auth_headers, "Accept-Language": "en"},
        json={
            "scope": "playable",
            "shelf_count": 3,
            "items_per_shelf": 4,
            "seed": 123,
        },
    )
    assert en_resp.status_code == 200, en_resp.text
    en_body = en_resp.json()
    assert en_body["scope"] == "playable"
    assert en_body["shelves"][0]["shelf_type"] == "dusty_library"
    assert en_body["shelves"][0]["title"] == "Dusty library"
    for shelf in en_body["shelves"]:
        assert all(item["can_play"] is True for item in shelf["items"])

    shelf_resp = client.post(
        "/discovery/roam/shelf",
        headers={**auth_headers, "Accept-Language": "en"},
        json={
            "shelf_type": "blind_box",
            "items_per_shelf": 4,
            "seed": 99,
        },
    )
    assert shelf_resp.status_code == 200, shelf_resp.text
    shelf_body = shelf_resp.json()
    assert shelf_body["shelf_key"] == "blind_box"
    assert shelf_body["shelf_type"] == "blind_box"
    assert shelf_body["title"] == "Surprise blind box"
    assert shelf_body["items"]

    invalid_resp = client.post(
        "/discovery/roam/shelf",
        headers={**auth_headers, "Accept-Language": "en"},
        json={"shelf_type": "not_a_real_shelf"},
    )
    assert invalid_resp.status_code == 422
    error = invalid_resp.json()["error"]
    assert error["code"] == "invalid_roam_filter"
    assert error["message"] == "Invalid roam filter"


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
