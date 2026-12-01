from datetime import date, datetime

import pytest

from src.model import Actor, Media, Movie, MovieActor


@pytest.fixture()
def actors(test_db, monkeypatch):
    monkeypatch.setattr(
        "src.service.catalog.actor_service.utc_now_for_db",
        lambda: datetime(2026, 9, 10),
    )
    monkeypatch.setattr(
        "src.model.catalog.actors.utc_now_for_db",
        lambda: datetime(2026, 9, 10),
    )
    young = Actor.create(
        name="年轻",
        gender=1,
        is_subscribed=True,
        birthday=date(2004, 9, 11),
        height_cm=160,
        bust_cm=82,
        waist_cm=60,
        hips_cm=90,
        cup="B",
    )
    older = Actor.create(
        name="年长",
        gender=1,
        is_subscribed=True,
        birthday=date(1996, 9, 10),
        height_cm=170,
        bust_cm=90,
        waist_cm=66,
        hips_cm=90,
        cup="C",
    )
    unknown = Actor.create(
        name="资料缺失", gender=1, is_subscribed=True, height_cm=161, cup=" b "
    )
    Actor.create(
        name="男优",
        gender=2,
        is_subscribed=True,
        birthday=date(2004, 9, 11),
        height_cm=160,
        cup="B",
    )
    return young, older, unknown


def test_list_actors_profile_filters_sorts_and_hover_fields(
    client, auth_headers, actors
):
    young, older, unknown = actors
    base = {"gender": "female", "subscription_status": "subscribed"}

    filtered = client.get(
        "/actors",
        headers=auth_headers,
        params={**base, "age_min": 21, "age_max": 21, "height_min": 155, "height_max": 165, "cups": "B"},
    )
    assert filtered.status_code == 200
    items = filtered.json()["items"]
    assert [item["id"] for item in items] == [young.id]
    assert items[0] == {
        **items[0],
        "birthday": "2004-09-11",
        "age": 21,
        "height_cm": 160,
        "bust_cm": 82,
        "waist_cm": 60,
        "hips_cm": 90,
        "cup": "B",
        "movie_count": 0,
        "is_subscribed": True,
    }

    for sort, expected_ids in (
        ("waist_hip_ratio:asc", [young.id, older.id, unknown.id]),
        ("age:asc", [young.id, older.id, unknown.id]),
        ("cup:desc", [older.id, unknown.id, young.id]),
    ):
        resp = client.get("/actors", headers=auth_headers, params={**base, "sort": sort})
        assert resp.status_code == 200
        assert [item["id"] for item in resp.json()["items"]] == expected_ids

    assert client.get("/actors", headers=auth_headers).json()["total"] == 4

    reversed_range = client.get(
        "/actors", headers=auth_headers, params={"age_min": 30, "age_max": 20}
    )
    assert reversed_range.status_code == 422
    assert reversed_range.json()["error"]["code"] == "invalid_actor_filter"


def test_actor_filter_options_follow_scope(client, auth_headers, actors):
    scoped = client.get(
        "/actors/filter-options",
        headers=auth_headers,
        params={"gender": "female", "subscription_status": "subscribed"},
    )
    assert scoped.status_code == 200
    assert scoped.json() == {
        "actor_count": 3,
        "as_of_date": "2026-09-10",
        "age": {"min": 21, "max": 30, "populated_count": 2},
        "height_cm": {"min": 160, "max": 170, "populated_count": 3},
        "cups": [{"value": "B", "count": 2}, {"value": "C", "count": 1}],
    }

    unscoped = client.get("/actors/filter-options", headers=auth_headers)
    assert unscoped.status_code == 200 and unscoped.json()["actor_count"] == 4


def test_actor_list_filters_playable_movies_and_sorts_by_count(
    client, auth_headers, make_library
):
    library = make_library("Playable", provider_key="not-installed")
    unsubscribed_actor = Actor.create(name="未订阅可播放", gender=1, is_subscribed=False)
    invalid_actor = Actor.create(name="无有效媒体", gender=1, is_subscribed=True)
    empty_actor = Actor.create(name="无作品", gender=1, is_subscribed=True)
    playable_actor = Actor.create(name="可播放", gender=1, is_subscribed=True)

    for index in range(2):
        movie = Movie.create(movie_number=f"PLAY-UNSUB-{index}", title="Playable")
        MovieActor.create(movie=movie, actor=unsubscribed_actor)
        Media.create(movie=movie, library=library, file_name=f"unsub-{index}.mp4")

    playable_movie = Movie.create(movie_number="PLAY-PLAYABLE", title="Playable")
    MovieActor.create(movie=playable_movie, actor=playable_actor)
    for index in range(2):
        Media.create(movie=playable_movie, library=library, file_name=f"playable-{index}.mp4")

    invalid_movie = Movie.create(movie_number="PLAY-INVALID", title="Invalid")
    MovieActor.create(movie=invalid_movie, actor=invalid_actor)
    Media.create(movie=invalid_movie, library=library, file_name="invalid.mp4", valid=False)

    filtered = client.get(
        "/actors",
        headers=auth_headers,
        params={"subscription_status": "subscribed", "has_playable_movies": "true"},
    )
    assert filtered.status_code == 200
    assert [item["id"] for item in filtered.json()["items"]] == [playable_actor.id]

    combined = client.get(
        "/actors",
        headers=auth_headers,
        params={"subscription_status": "all", "has_playable_movies": "true", "query": "可播放"},
    )
    assert {item["id"] for item in combined.json()["items"]} == {
        playable_actor.id,
        unsubscribed_actor.id,
    }

    descending = client.get(
        "/actors",
        headers=auth_headers,
        params={"subscription_status": "all", "sort": "playable_movie_count:desc"},
    )
    assert [item["id"] for item in descending.json()["items"]] == [
        unsubscribed_actor.id,
        playable_actor.id,
        empty_actor.id,
        invalid_actor.id,
    ]

    ascending = client.get(
        "/actors",
        headers=auth_headers,
        params={"subscription_status": "all", "sort": "playable_movie_count:asc"},
    )
    assert [item["id"] for item in ascending.json()["items"]] == [
        invalid_actor.id,
        empty_actor.id,
        playable_actor.id,
        unsubscribed_actor.id,
    ]
