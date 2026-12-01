from datetime import date, datetime, time, timedelta

import pytest

from src.model import Actor, Media, MediaLibrary, Movie, MovieActor
from src.service.discovery import hot_actress_release_service

TODAY = date(2026, 8, 23)


def _create_movie(
    movie_number: str,
    release_date: date,
    heat: int,
    actors: list[Actor],
    *,
    is_collection: bool = False,
) -> Movie:
    movie = Movie.create(
        movie_number=movie_number,
        title=movie_number,
        release_date=datetime.combine(release_date, time.min),
        heat=heat,
        is_collection=is_collection,
    )
    for actor in actors:
        MovieActor.create(movie=movie, actor=actor)
    return movie


def test_hot_actress_releases_filter_evidence_attach_media_and_score(
    test_db, monkeypatch
):
    monkeypatch.setattr(hot_actress_release_service, "_today", lambda: TODAY)
    actress = Actor.create(name="lead", gender=1)
    second_actress = Actor.create(name="second", gender=1)
    male_actor = Actor.create(name="male", gender=2)

    for index, (age_days, heat) in enumerate([(170, 900), (140, 600), (100, 300)], start=1):
        _create_movie(f"HISTORY-{index}", TODAY - timedelta(days=age_days), heat, [actress])

    # 多女优、尚未成熟和合集都不能作为女优历史表现的证据。
    _create_movie("MULTI-FEMALE", TODAY - timedelta(days=90), 100_000, [actress, second_actress])
    _create_movie("TOO-NEW", TODAY - timedelta(days=30), 100_000, [actress])
    _create_movie("COLLECTION", TODAY - timedelta(days=90), 100_000, [actress], is_collection=True)

    first_new = _create_movie("NEW-1", TODAY + timedelta(days=10), 0, [actress])
    library = MediaLibrary.create(name="Hot release library", provider_key="not-installed")
    media = Media.create(movie=first_new, library=library, file_name="new.mp4", resolution="1920x1080")
    _create_movie("NEW-2", TODAY + timedelta(days=20), 0, [actress, second_actress])
    _create_movie("SELF-HISTORY", TODAY - timedelta(days=80), 100_000, [actress])
    _create_movie("MALE-ONLY", TODAY + timedelta(days=15), 0, [male_actor])
    _create_movie("COLLECTION-CANDIDATE", TODAY + timedelta(days=15), 0, [actress], is_collection=True)

    response = hot_actress_release_service.list_items(page=1, page_size=20)
    by_number = {item.movie_number: item for item in response.items}

    assert response.total == 5
    assert set(by_number) == {"MULTI-FEMALE", "NEW-1", "NEW-2", "SELF-HISTORY", "TOO-NEW"}
    assert by_number["NEW-1"].media_count == 1
    assert by_number["NEW-1"].media_items[0].media_id == media.id
    assert by_number["NEW-1"].media_items[0].library_name == library.name
    assert by_number["NEW-1"].can_play is True
    assert by_number["NEW-2"].hot_actress.id == actress.id
    # SELF-HISTORY 必须排除自身热度，只按另外 3 部成熟单女优历史作品计分。
    assert by_number["SELF-HISTORY"].hot_actress.historical_movie_count == 3
    assert by_number["SELF-HISTORY"].recommendation_score == pytest.approx(1.6303, abs=1e-4)
    assert by_number["NEW-1"].recommendation_score > by_number["SELF-HISTORY"].recommendation_score


def test_hot_actress_releases_paginate_scored_movies(test_db, monkeypatch):
    monkeypatch.setattr(hot_actress_release_service, "_today", lambda: TODAY)
    actress = Actor.create(name="lead", gender=1)
    for index, age_days in enumerate((170, 140, 100), start=1):
        _create_movie(f"HISTORY-{index}", TODAY - timedelta(days=age_days), 900, [actress])
    for index in range(3):
        _create_movie(f"NEW-{index}", TODAY + timedelta(days=index), 0, [actress])

    first_page = hot_actress_release_service.list_items(page=1, page_size=2)
    second_page = hot_actress_release_service.list_items(page=2, page_size=2)

    assert first_page.total == 3
    assert [item.movie_number for item in first_page.items] == ["NEW-2", "NEW-1"]
    assert [item.movie_number for item in second_page.items] == ["NEW-0"]
