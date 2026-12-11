from datetime import date, datetime
from functools import partial
from types import SimpleNamespace

import pytest
from playhouse.test_utils import count_queries

from src.model import (
    Actor,
    DailyRecommendationItem,
    Image,
    Media,
    MediaLibrary,
    MediaThumbnail,
    MomentRecommendation,
    Movie,
    MovieActor,
    MovieSeries,
    MovieTag,
    Playlist,
    PlaylistMovie,
    RankingItem,
    Tag,
)
from src.schema.catalog.movies import MovieListStatus
from src.service.catalog import movie_query_service, tag_service
from src.service.collections import playlist_service
from src.service.discovery import (
    daily_recommendation_service,
    moment_recommendation_service,
    ranking_service,
    recommendation_service,
)
from src.service.discovery.ranking_service import (
    RANKING_SOURCES,
    RankingBoardDefinition,
    RankingSourceDefinition,
)


@pytest.fixture()
def media_movies(test_db):
    actor = Actor.create(name="Actor", is_subscribed=True)
    series = MovieSeries.create(name="Media series")
    tag = Tag.create(name="media tag")
    playlist = Playlist.create(name="Media playlist")
    libraries = [
        MediaLibrary.create(
            name=name,
            provider_key="not-installed",
            provider_config={"secret": "private-library"},
        )
        for name in ["Local", "Cloud"]
    ]
    movies = []
    for i in range(3):
        movie = Movie.create(
            movie_number=f"MEDIA-{i:03d}",
            title=f"Movie {i}",
            series=series,
            is_collection=False,
        )
        movies.append(movie)
        MovieActor.create(movie=movie, actor=actor)
        MovieTag.create(movie=movie, tag=tag)
        PlaylistMovie.create(playlist=playlist, movie=movie)
        DailyRecommendationItem.create(
            movie=movie,
            snapshot_date=date(2026, 9, 13),
            rank=i + 1,
            generated_at=datetime(2026, 9, 13),
        )
    first = Media.create(
        movie=movies[0],
        library=libraries[0],
        file_name="first.mp4",
        resolution="3840x2160",
        duration_seconds=7200,
        file_size_bytes=9000000000,
        video_info={"container": {"bit_rate": 10000000}, "video": {"bit_rate": 9000000}},
        storage_ref={"private": "private-storage"},
    )
    second = Media.create(
        movie=movies[0], library=libraries[1], file_name="second.mp4", valid=False
    )
    invalid = Media.create(
        movie=movies[1], library=libraries[1], file_name="invalid.mp4", valid=False
    )
    return SimpleNamespace(
        actor=actor,
        series=series,
        tag=tag,
        playlist=playlist,
        movies=movies,
        libraries=libraries,
        media=[first, second, invalid],
    )


def _assert_media_payload(items, data):
    by_number = {item["movie_number"]: item for item in items}
    first = by_number[data.movies[0].movie_number]
    assert first["media_count"] == 2
    assert first["can_play"] is True
    assert [item["media_id"] for item in first["media_items"]] == [
        m.id for m in data.media[:2]
    ]
    assert first["media_items"][0] == {
        "media_id": data.media[0].id,
        "library_id": data.libraries[0].id,
        "library_name": "Local",
        "library_mode": "managed",
        "provider_key": "not-installed",
        "file_name": "first.mp4",
        "resolution": "3840x2160",
        "duration_seconds": 7200,
        "file_size_bytes": 9000000000,
        "valid": True,
        "video_info": {
            "container": {"bit_rate": 10000000},
            "video": {"bit_rate": 9000000},
        },
        "tags": [],
        "is_media_tags_manually_managed": False,
    }
    second = first["media_items"][1]
    assert second["library_name"] == "Cloud"
    assert second["valid"] is False
    assert second["video_info"] is None
    assert second["resolution"] is None
    if data.movies[1].movie_number in by_number:
        invalid = by_number[data.movies[1].movie_number]
        assert invalid["media_count"] == 1
        assert invalid["can_play"] is False
    if data.movies[2].movie_number in by_number:
        empty = by_number[data.movies[2].movie_number]
        assert empty["media_count"] == 0
        assert empty["media_items"] == []
        assert empty["can_play"] is False


def test_all_catalog_and_discovery_lists_return_consistent_media(
    media_movies, monkeypatch
):
    data = media_movies
    monkeypatch.setitem(
        RANKING_SOURCES,
        "test",
        RankingSourceDefinition(
            key="test",
            name="Test",
            boards=(RankingBoardDefinition(key="all", name="All"),),
        ),
    )
    for i, movie in enumerate(data.movies):
        RankingItem.create(
            source_key="test",
            board_key="all",
            rank=i + 1,
            movie=movie,
            movie_number=movie.movie_number,
        )
    image = Image.create(origin="thumb.jpg")
    thumbnail = MediaThumbnail.create(media=data.media[0], image=image, offset=30)
    MomentRecommendation.create(
        movie=data.movies[0],
        media=data.media[0],
        thumbnail=thumbnail,
        offset_seconds=30,
        rank=1,
        strategy="test",
        reason="test",
        generated_at=datetime(2026, 9, 13),
    )

    loaders = [
        (movie_query_service.list_movies, 3),
        (partial(movie_query_service.list_movies, actor_id=data.actor.id), 3),
        (movie_query_service.list_latest_movies, 2),
        (movie_query_service.list_subscribed_actor_latest_movies, 3),
        (partial(movie_query_service.list_movies_by_series, series_id=data.series.id), 3),
        (partial(tag_service.list_tag_movies, tag_id=data.tag.id), 3),
        (partial(playlist_service.list_playlist_movies, playlist_id=data.playlist.id), 3),
        (daily_recommendation_service.list_items, 3),
        (partial(ranking_service.list_board_items, "test", "all", None), 3),
    ]
    for load, expected_total in loaders:
        response = load().model_dump(mode="json")
        _assert_media_payload(response["items"], data)
        assert response["total"] == expected_total

    local_search = movie_query_service.list_movies(query="MEDIA-000")
    assert local_search.total == 1
    _assert_media_payload([item.model_dump(mode="json") for item in local_search.items], data)

    playable = movie_query_service.list_movies(status=MovieListStatus.PLAYABLE)
    assert playable.total == 1 and playable.items[0].media_count == 2

    store = SimpleNamespace(
        search_many=lambda ids, limit: {
            ids[0]: [SimpleNamespace(movie_id=m.id, score=0.9) for m in data.movies],
        }
    )
    similar = [
        item.model_dump(mode="json")
        for item in recommendation_service.list_similar_resources("MEDIA-000", store=store)
    ]
    _assert_media_payload(similar, data)
    assert all(item["similarity_score"] == 0.9 for item in similar)

    moments = moment_recommendation_service.list_items().model_dump(mode="json")
    assert moments["total"] == 1
    _assert_media_payload([item["movie"] for item in moments["items"]], data)


def test_latest_and_subscribed_actor_latest_filters(test_db):
    library = MediaLibrary.create(name="Latest", provider_key="not-installed")
    subscribed = Actor.create(name="Subscribed", is_subscribed=True)
    unsubscribed = Actor.create(name="Unsubscribed", is_subscribed=False)
    older = Movie.create(
        movie_number="SUB-OLD", title="Older", release_date=datetime(2024, 1, 1)
    )
    newer = Movie.create(
        movie_number="SUB-NEW", title="Newer", release_date=datetime(2025, 1, 1)
    )
    collection = Movie.create(
        movie_number="SUB-COLL",
        title="Collection",
        release_date=datetime(2026, 1, 1),
        is_collection=True,
    )
    blacklisted = Movie.create(
        movie_number="SUB-HIDDEN",
        title="Hidden",
        release_date=datetime(2026, 2, 1),
        is_blacklisted=True,
    )
    unsub_movie = Movie.create(
        movie_number="UNSUB-1", title="Unsub", release_date=datetime(2026, 3, 1)
    )
    for movie in (older, newer, collection):
        MovieActor.create(movie=movie, actor=subscribed)
    MovieActor.create(movie=unsub_movie, actor=unsubscribed)
    for movie in (older, newer, collection, blacklisted, unsub_movie):
        Media.create(movie=movie, library=library, file_name=f"{movie.movie_number}.mp4")

    latest = movie_query_service.list_latest_movies()
    assert "SUB-HIDDEN" not in [item.movie_number for item in latest.items]
    assert latest.total == 4

    sub_latest = movie_query_service.list_subscribed_actor_latest_movies()
    assert sub_latest.total == 2
    assert [item.movie_number for item in sub_latest.items] == ["SUB-NEW", "SUB-OLD"]


def test_movie_media_queries_scale_constantly_and_preserve_pagination(test_db):
    library = MediaLibrary.create(name="Bulk", provider_key="not-installed")
    actor = Actor.create(name="Bulk actor", is_subscribed=True)
    series = MovieSeries.create(name="Bulk series")
    with test_db.atomic():
        for i in range(25):
            movie = Movie.create(
                movie_number=f"BULK-{i:03d}",
                title="Bulk",
                series=series,
                is_collection=False,
            )
            MovieActor.create(movie=movie, actor=actor)
            for copy in range(2):
                Media.create(movie=movie, library=library, file_name=f"{i}-{copy}.mp4")

    loaders = [
        movie_query_service.list_movies,
        partial(movie_query_service.list_movies, actor_id=actor.id),
        movie_query_service.list_latest_movies,
        movie_query_service.list_subscribed_actor_latest_movies,
        partial(movie_query_service.list_movies_by_series, series_id=series.id),
    ]
    for load in loaders:
        with count_queries(only_select=True) as small:
            first = load(page_size=1)
        with count_queries(only_select=True) as large:
            batch = load(page_size=20)
        # 无论每页 1 条还是 20 条，查询次数应保持常量（不发生 N+1）。
        assert small.count == large.count
        assert first.total == batch.total == 25
        assert len(batch.items) == 20
        assert all(item.media_count == 2 for item in batch.items)
        page2 = load(page=2, page_size=20)
        assert len(page2.items) == 5
        assert not {item.id for item in batch.items} & {item.id for item in page2.items}
        empty = load(page=3, page_size=20)
        assert empty.items == [] and empty.total == 25


def test_resolution_tiers_use_highest_valid_media_across_movies_and_playlists(test_db):
    library = MediaLibrary.create(name="Resolution", provider_key="not-installed")
    playlist = Playlist.create(name="Resolution")
    cases = [
        ("TIER-8K", ["7680x3840", "4096x4096"], "8K"),
        ("TIER-4K-HIGH", ["1920x1080", "7679x4320"], "4K"),
        ("TIER-4K-WIDE", ["3840x1600"], "4K"),
        ("TIER-2K", ["3839x2160"], "2K"),
        ("TIER-1080P", ["1920x1080"], "1080P"),
        ("TIER-720P", ["1280x720"], "720P"),
        ("TIER-480P", ["854x480"], "480P"),
        ("TIER-360P", ["640x360"], "360P"),
        ("TIER-NONE", ["0x4320", "8192x0", "bad", None], None),
    ]
    for number, resolutions, _tier in cases:
        movie = Movie.create(movie_number=number, title=number)
        PlaylistMovie.create(playlist=playlist, movie=movie)
        for idx, res in enumerate(resolutions):
            Media.create(movie=movie, library=library, file_name=f"{number}-{idx}.mp4", resolution=res)
    # 失效的 8K 副本不得拉高 1080P 影片的分辨率档位。
    Media.create(
        movie="TIER-1080P",
        library=library,
        file_name="invalid-8k.mp4",
        resolution="15360x8640",
        valid=False,
    )

    options = playlist_service.list_playlist_resolutions(playlist.id)
    assert {opt.resolution: opt.count for opt in options} == {
        "8K": 1,
        "4K": 2,
        "2K": 1,
        "1080P": 1,
        "720P": 1,
        "480P": 1,
        "360P": 1,
    }
    for tier, expected in [
        ("8K", ["TIER-8K"]),
        ("4K", ["TIER-4K-HIGH", "TIER-4K-WIDE"]),
        ("2K", ["TIER-2K"]),
        ("1080P", ["TIER-1080P"]),
        ("720P", ["TIER-720P"]),
        ("480P", ["TIER-480P"]),
        ("360P", ["TIER-360P"]),
    ]:
        for list_fn in (
            movie_query_service.list_movies,
            partial(playlist_service.list_playlist_movies, playlist.id),
        ):
            result = list_fn(resolution=tier)
            assert sorted(item.movie_number for item in result.items) == expected
            assert result.total == len(expected)


def test_movie_cards_attach_actor_names_with_female_priority_override_and_limit(
    test_db,
):
    male = Actor.create(name="男优甲", gender=2)
    female_override = Actor.create(
        name="原名A", display_name_override="显示名A", gender=1
    )
    female_two = Actor.create(name="女优B", gender=1)
    female_three = Actor.create(name="女优C", gender=1)
    female_four = Actor.create(name="女优D", gender=1)
    duplicate_name = Actor.create(name="显示名A", gender=1)

    with_actors = Movie.create(movie_number="ACT-001", title="with actors")
    Movie.create(movie_number="ACT-002", title="no actors")

    # 故意先插男优，再插重复显示名与多位女优，验证女优优先、去重和 3 人上限。
    MovieActor.create(movie=with_actors, actor=male)
    MovieActor.create(movie=with_actors, actor=female_override)
    MovieActor.create(movie=with_actors, actor=duplicate_name)
    MovieActor.create(movie=with_actors, actor=female_two)
    MovieActor.create(movie=with_actors, actor=female_three)
    MovieActor.create(movie=with_actors, actor=female_four)

    result = movie_query_service.list_movies()
    by_number = {item.movie_number: item for item in result.items}
    assert by_number["ACT-001"].actor_names == ["显示名A", "女优B", "女优C"]
    assert by_number["ACT-002"].actor_names == []
