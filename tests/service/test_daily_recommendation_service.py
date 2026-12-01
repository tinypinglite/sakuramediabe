from datetime import date, datetime

from src.model import (
    PLAYLIST_KIND_RECENTLY_PLAYED,
    DailyRecommendationItem,
    Movie,
    Playlist,
    PlaylistMovie,
)
from src.service.discovery import daily_recommendation_service


def test_generate_latest_snapshot_empty_db_emits_progress(test_db):
    payloads: list[dict] = []

    stats = daily_recommendation_service.generate_latest_snapshot(
        target_date=date(2026, 9, 11),
        progress_callback=payloads.append,
    )

    assert stats["candidate_movies"] == 0
    assert stats["stored_items"] == 0
    assert payloads
    assert all(payload.get("text") for payload in payloads)
    assert all("current" in payload and "total" in payload for payload in payloads)


def test_generate_latest_snapshot_filters_ineligible_and_respects_limit(test_db):
    included_a = Movie.create(
        movie_number="DAILY-CANDIDATE-1",
        title="candidate-1",
        heat=12,
        release_date=datetime(2026, 1, 2, 3, 4, 5),
        is_subscribed=True,
    )
    included_b = Movie.create(
        movie_number="DAILY-CANDIDATE-2",
        title="candidate-2",
        heat=20,
        release_date=datetime(2026, 1, 3, 3, 4, 5),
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

    stats = daily_recommendation_service.generate_latest_snapshot(
        target_date=date(2026, 9, 11),
        limit=1,
    )

    assert stats["candidate_movies"] == 2
    assert stats["stored_items"] == 1
    stored_ids = [item.movie_id for item in DailyRecommendationItem.select()]
    assert len(stored_ids) == 1
    assert stored_ids[0] in {included_a.id, included_b.id}

    zero_stats = daily_recommendation_service.generate_latest_snapshot(
        target_date=date(2026, 9, 12),
        limit=0,
    )
    assert zero_stats["candidate_movies"] == 2
    assert zero_stats["stored_items"] == 0
    assert (
        DailyRecommendationItem.select()
        .where(DailyRecommendationItem.snapshot_date == date(2026, 9, 12))
        .count()
        == 0
    )


def test_load_recent_seed_ids_filters_ineligible_movies_and_keeps_global_order(
    test_db,
):
    playlist = Playlist.create(kind=PLAYLIST_KIND_RECENTLY_PLAYED, name="最近播放")
    oldest = Movie.create(movie_number="DAILY-SEED-1", title="oldest")
    middle = Movie.create(movie_number="DAILY-SEED-2", title="middle")
    newest = Movie.create(movie_number="DAILY-SEED-3", title="newest")
    blacklisted = Movie.create(
        movie_number="DAILY-SEED-4", title="blacklisted", is_blacklisted=True
    )
    collection = Movie.create(
        movie_number="DAILY-SEED-5", title="collection", is_collection=True
    )
    for movie, updated_at in [
        (oldest, datetime(2026, 1, 1)),
        (middle, datetime(2026, 1, 2)),
        (blacklisted, datetime(2026, 1, 4)),
        (collection, datetime(2026, 1, 5)),
        (newest, datetime(2026, 1, 3)),
    ]:
        PlaylistMovie.create(playlist=playlist, movie=movie, updated_at=updated_at)

    seed_ids = daily_recommendation_service._load_recent_seed_ids(
        {oldest.id, middle.id, newest.id, blacklisted.id, collection.id}
    )

    assert seed_ids == [newest.id, middle.id, oldest.id]
