from datetime import date, datetime

import pytest

from src.model import (
    PLAYLIST_KIND_RECENTLY_PLAYED,
    DailyRecommendationItem,
    Movie,
    Playlist,
    PlaylistMovie,
)
from src.service.discovery import daily_recommendation_service
from src.service.discovery.daily_recommendation_service import (
    COLD_START_WEIGHTS,
    REGULAR_WEIGHTS,
    _CandidateMovie,
)


def test_daily_recommendation_weights_remain_normalized_after_hot_review_removal():
    assert "hot_review" not in REGULAR_WEIGHTS
    assert "hot_review" not in COLD_START_WEIGHTS
    assert sum(REGULAR_WEIGHTS.values()) == pytest.approx(1.0)
    assert sum(COLD_START_WEIGHTS.values()) == pytest.approx(1.0)


def test_generate_latest_snapshot_emits_visible_progress(test_db, monkeypatch):
    monkeypatch.setattr(
        daily_recommendation_service,
        "_load_candidate_movies",
        list,
    )
    payloads: list[dict] = []

    stats = daily_recommendation_service.generate_latest_snapshot(
        target_date=date(2026, 9, 11),
        progress_callback=payloads.append,
    )

    assert stats["candidate_movies"] == 0
    assert payloads
    assert all(payload.get("text") for payload in payloads)
    assert all("current" in payload and "total" in payload for payload in payloads)


def test_load_candidate_movies_returns_compact_candidates(test_db):
    included = Movie.create(
        movie_number="DAILY-CANDIDATE-1",
        title="candidate",
        heat=12,
        release_date=datetime(2026, 1, 2, 3, 4, 5),
        is_subscribed=True,
    )
    Movie.create(
        movie_number="DAILY-COLLECTION-1",
        title="collection",
        is_collection=True,
    )
    Movie.create(
        movie_number="DAILY-BLACKLISTED-1",
        title="blacklisted",
        is_blacklisted=True,
    )

    candidates = daily_recommendation_service._load_candidate_movies()

    assert candidates == [
        _CandidateMovie(
            id=included.id,
            heat=12,
            release_date=datetime(2026, 1, 2, 3, 4, 5),
            created_at=included.created_at,
            is_subscribed=True,
        )
    ]


def test_load_recent_seed_ids_filters_ineligible_movies_and_keeps_global_order(
    test_db,
):
    playlist = Playlist.create(
        kind=PLAYLIST_KIND_RECENTLY_PLAYED,
        name="最近播放",
    )
    oldest = Movie.create(movie_number="DAILY-SEED-1", title="oldest")
    middle = Movie.create(movie_number="DAILY-SEED-2", title="middle")
    newest = Movie.create(movie_number="DAILY-SEED-3", title="newest")
    blacklisted = Movie.create(
        movie_number="DAILY-SEED-4",
        title="blacklisted",
        is_blacklisted=True,
    )
    collection = Movie.create(
        movie_number="DAILY-SEED-5",
        title="collection",
        is_collection=True,
    )
    PlaylistMovie.create(
        playlist=playlist,
        movie=oldest,
        updated_at=datetime(2026, 1, 1),
    )
    PlaylistMovie.create(
        playlist=playlist,
        movie=middle,
        updated_at=datetime(2026, 1, 2),
    )
    PlaylistMovie.create(
        playlist=playlist,
        movie=blacklisted,
        updated_at=datetime(2026, 1, 4),
    )
    PlaylistMovie.create(
        playlist=playlist,
        movie=collection,
        updated_at=datetime(2026, 1, 5),
    )
    PlaylistMovie.create(
        playlist=playlist,
        movie=newest,
        updated_at=datetime(2026, 1, 3),
    )

    seed_ids = daily_recommendation_service._load_recent_seed_ids(
        {oldest.id, middle.id, newest.id, blacklisted.id, collection.id}
    )

    assert seed_ids == [newest.id, middle.id, oldest.id]


def _candidate(movie_id: int, release_date: datetime, created_at: datetime):
    return _CandidateMovie(
        id=movie_id,
        heat=0,
        release_date=release_date,
        created_at=created_at,
    )


def test_score_movies_keeps_top_limit_with_tie_breakers(test_db, monkeypatch):
    movies = [
        _candidate(1, datetime(2026, 1, 1), datetime(2026, 1, 1)),
        _candidate(2, datetime(2026, 1, 2), datetime(2026, 1, 1)),
        _candidate(3, datetime(2026, 1, 2), datetime(2026, 1, 2)),
        _candidate(4, datetime(2026, 1, 2), datetime(2026, 1, 2)),
    ]
    monkeypatch.setattr(
        daily_recommendation_service,
        "_load_recent_seed_ids",
        lambda _candidate_ids: [],
    )
    monkeypatch.setattr(
        daily_recommendation_service,
        "_load_subscribed_actor_movie_ids",
        lambda _candidate_ids: set(),
    )
    monkeypatch.setattr(
        daily_recommendation_service,
        "_load_similarity_scores",
        lambda _seed_ids, _candidate_ids: {},
    )
    monkeypatch.setattr(
        daily_recommendation_service, "_load_heat_scores", lambda _movies: {}
    )
    monkeypatch.setattr(
        daily_recommendation_service, "_load_ranking_scores", lambda _ids: {}
    )
    monkeypatch.setattr(
        daily_recommendation_service,
        "_build_freshness_scores",
        lambda _movies: {movie.id: 0.0 for movie in movies},
    )

    scored, _stats = daily_recommendation_service._score_movies(movies, limit=3)

    assert [item.movie.id for item in scored] == [4, 3, 2]


def test_score_movies_limit_zero_returns_empty_list(test_db, monkeypatch):
    movies = [_candidate(1, datetime(2026, 1, 1), datetime(2026, 1, 1))]
    monkeypatch.setattr(
        daily_recommendation_service,
        "_load_recent_seed_ids",
        lambda _candidate_ids: [],
    )
    monkeypatch.setattr(
        daily_recommendation_service,
        "_load_subscribed_actor_movie_ids",
        lambda _candidate_ids: set(),
    )
    monkeypatch.setattr(
        daily_recommendation_service,
        "_load_similarity_scores",
        lambda _seed_ids, _candidate_ids: {},
    )
    monkeypatch.setattr(
        daily_recommendation_service, "_load_heat_scores", lambda _movies: {}
    )
    monkeypatch.setattr(
        daily_recommendation_service, "_load_ranking_scores", lambda _ids: {}
    )

    scored, stats = daily_recommendation_service._score_movies(movies, limit=0)

    assert scored == []
    assert stats["candidate_movies"] == 1


def test_generate_latest_snapshot_limit_zero_stores_nothing(test_db):
    Movie.create(movie_number="DAILY-LIMIT-ZERO-1", title="limit zero")

    stats = daily_recommendation_service.generate_latest_snapshot(
        target_date=date(2026, 9, 11),
        limit=0,
    )

    assert stats["candidate_movies"] == 1
    assert stats["stored_items"] == 0
    assert DailyRecommendationItem.select().count() == 0
