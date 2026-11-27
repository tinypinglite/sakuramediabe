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
from src.service.catalog.movie_query_service import MovieQueryService
from src.service.catalog.tag_service import TagService
from src.service.collections.playlist_service import PlaylistService
from src.service.discovery.daily_recommendation_service import (
    DailyRecommendationService,
)
from src.service.discovery.ranking_service import (
    RANKING_SOURCES,
    RankingBoardDefinition,
    RankingCatalogService,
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
            name=name, provider_key="not-installed", provider_config={"secret": "private-library"},
        )
        for name in ["Local", "Cloud"]
    ]
    movies = []
    for i in range(3):
        movie = Movie.create(
            movie_number=f"MEDIA-{i:03d}", title=f"Movie {i}",
            series=series, is_collection=False,
        )
        movies.append(movie)
        MovieActor.create(movie=movie, actor=actor)
        MovieTag.create(movie=movie, tag=tag)
        PlaylistMovie.create(playlist=playlist, movie=movie)
        DailyRecommendationItem.create(
            movie=movie, snapshot_date=date(2026, 9, 13), rank=i + 1,
            generated_at=datetime(2026, 9, 13),
        )
    first = Media.create(
        movie=movies[0], library=libraries[0], file_name="first.mp4",
        resolution="3840x2160", duration_seconds=7200, file_size_bytes=9000000000,
        video_info={"container": {"bit_rate": 10000000}, "video": {"bit_rate": 9000000}},
        storage_ref={"private": "private-storage"},
    )
    second = Media.create(movie=movies[0], library=libraries[1], file_name="second.mp4", valid=False)
    invalid = Media.create(movie=movies[1], library=libraries[1], file_name="invalid.mp4", valid=False)
    return SimpleNamespace(
        actor=actor, series=series, tag=tag, playlist=playlist, movies=movies,
        libraries=libraries, media=[first, second, invalid],
    )


def _assert_media_payload(items, data):
    by_number = {item["movie_number"]: item for item in items}
    first = by_number[data.movies[0].movie_number]
    assert first["media_count"] == 2
    assert first["can_play"] is True
    assert [item["media_id"] for item in first["media_items"]] == [m.id for m in data.media[:2]]
    media = first["media_items"][0]
    assert media == {
        "media_id": data.media[0].id,
        "library_id": data.libraries[0].id, "library_name": "Local",
        "provider_key": "not-installed", "file_name": "first.mp4",
        "resolution": "3840x2160", "duration_seconds": 7200,
        "file_size_bytes": 9000000000, "valid": True,
        "video_info": {"container": {"bit_rate": 10000000}, "video": {"bit_rate": 9000000}},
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


def test_all_catalog_lists_return_consistent_media(media_movies):
    data = media_movies
    loaders = [
        MovieQueryService.list_movies,
        partial(MovieQueryService.list_movies, actor_id=data.actor.id),
        MovieQueryService.list_latest_movies,
        MovieQueryService.list_subscribed_actor_latest_movies,
        partial(MovieQueryService.list_movies_by_series, series_id=data.series.id),
        partial(TagService.list_tag_movies, tag_id=data.tag.id),
        partial(PlaylistService.list_playlist_movies, playlist_id=data.playlist.id),
        DailyRecommendationService.list_items,
    ]
    for load in loaders:
        response = load().model_dump(mode="json")
        _assert_media_payload(response["items"], data)
        assert response["total"] == (2 if load == MovieQueryService.list_latest_movies else 3)
    local_search = MovieQueryService.list_movies(query="MEDIA-000")
    assert local_search.total == 1
    _assert_media_payload(
        [item.model_dump(mode="json") for item in local_search.items],
        data,
    )
    playable = MovieQueryService.list_movies(status=MovieListStatus.PLAYABLE)
    assert playable.total == 1
    assert playable.items[0].media_count == 2


def test_latest_movies_total_and_items_exclude_blacklisted_movies(test_db):
    library = MediaLibrary.create(name="Latest", provider_key="not-installed")
    visible = Movie.create(movie_number="LATEST-VISIBLE", title="Visible")
    hidden = Movie.create(
        movie_number="LATEST-HIDDEN",
        title="Hidden",
        is_blacklisted=True,
    )
    Media.create(movie=visible, library=library, file_name="visible.mp4")
    Media.create(movie=hidden, library=library, file_name="hidden.mp4")

    response = MovieQueryService.list_latest_movies()

    assert response.total == 1
    assert [item.movie_number for item in response.items] == ["LATEST-VISIBLE"]


def test_subscribed_actor_latest_filters_and_orders_movies(test_db):
    library = MediaLibrary.create(name="Subscribed latest", provider_key="not-installed")
    subscribed = Actor.create(name="Subscribed", is_subscribed=True)
    unsubscribed = Actor.create(name="Unsubscribed", is_subscribed=False)
    older = Movie.create(
        movie_number="SUBSCRIBED-OLD",
        title="Older",
        release_date=datetime(2024, 1, 1),
    )
    newer = Movie.create(
        movie_number="SUBSCRIBED-NEW",
        title="Newer",
        release_date=datetime(2025, 1, 1),
    )
    collection = Movie.create(
        movie_number="SUBSCRIBED-COLLECTION",
        title="Collection",
        release_date=datetime(2026, 1, 1),
        is_collection=True,
    )
    hidden = Movie.create(
        movie_number="UNSUBSCRIBED-ACTOR",
        title="Hidden",
        release_date=datetime(2026, 2, 1),
    )
    for movie in (older, newer, collection):
        MovieActor.create(movie=movie, actor=subscribed)
    MovieActor.create(movie=hidden, actor=unsubscribed)
    for movie in (older, newer, collection, hidden):
        Media.create(movie=movie, library=library, file_name=f"{movie.movie_number}.mp4")

    response = MovieQueryService.list_subscribed_actor_latest_movies()

    assert response.total == 2
    assert [item.movie_number for item in response.items] == [
        "SUBSCRIBED-NEW",
        "SUBSCRIBED-OLD",
    ]


def test_rankings_reuse_media_query(media_movies, monkeypatch):
    data = media_movies
    monkeypatch.setitem(
        RANKING_SOURCES, "test", RankingSourceDefinition(
            key="test", name="Test", boards=(RankingBoardDefinition(key="all", name="All"),),
        ),
    )
    for i, movie in enumerate(data.movies):
        RankingItem.create(source_key="test", board_key="all", rank=i + 1, movie=movie, movie_number=movie.movie_number)
    with count_queries(only_select=True) as queries:
        response = RankingCatalogService.list_board_items("test", "all", None).model_dump(mode="json")
    assert queries.count == 7
    _assert_media_payload(response["items"], data)


def test_movie_media_queries_stay_constant_and_preserve_pagination(test_db):
    library = MediaLibrary.create(name="Bulk", provider_key="not-installed")
    actor = Actor.create(name="Bulk actor", is_subscribed=True)
    series = MovieSeries.create(name="Bulk series")
    with test_db.atomic():
        for i in range(100):
            movie = Movie.create(movie_number=f"BULK-{i:03d}", title="Bulk", series=series, is_collection=False)
            MovieActor.create(movie=movie, actor=actor)
            for copy in range(2):
                Media.create(movie=movie, library=library, file_name=f"{i}-{copy}.mp4")
    # 所有非空列表都有一条批量观看进度查询；list_movies 额外有一条 my_score 查询。
    loaders = [
        (MovieQueryService.list_movies, 6),
        (partial(MovieQueryService.list_movies, actor_id=actor.id), 6),
        (MovieQueryService.list_latest_movies, 5),
        (MovieQueryService.list_subscribed_actor_latest_movies, 5),
        (partial(MovieQueryService.list_movies_by_series, series_id=series.id), 5),
    ]
    for load, expected_query_count in loaders:
        for page_size in (1, 20, 100):
            with count_queries(only_select=True) as queries:
                payload = load(page_size=page_size).model_dump(mode="json")
            assert queries.count == expected_query_count
            assert payload["total"] == 100
            assert len(payload["items"]) == page_size
            assert all(item["media_count"] == 2 for item in payload["items"])
        page1 = load(page=1, page_size=20)
        page2 = load(page=2, page_size=20)
        assert not {item.id for item in page1.items} & {item.id for item in page2.items}
        with count_queries(only_select=True) as queries:
            empty = load(page=6, page_size=20).model_dump(mode="json")
        assert queries.count == 2
        assert empty["items"] == []
        assert empty["total"] == 100


def test_similar_movies_return_media_without_additional_flag_query(media_movies):
    from src.service.discovery.recommendation_service import MovieRecommendationService

    data = media_movies
    store = SimpleNamespace(search_many=lambda ids, limit: {
        ids[0]: [SimpleNamespace(movie_id=movie.id, score=0.9) for movie in data.movies],
    })
    service = MovieRecommendationService(store=store)
    with count_queries(only_select=True) as queries:
        items = [item.model_dump(mode="json") for item in service.list_similar_resources("MEDIA-000")]
    assert queries.count == 5
    _assert_media_payload(items, data)
    assert all(item["similarity_score"] == 0.9 for item in items)


def test_moment_recommendations_include_all_media_for_the_movie(media_movies):
    from src.service.discovery.moment_recommendation_service import (
        MomentRecommendationService,
    )

    data = media_movies
    image = Image.create(origin="thumb.jpg")
    thumbnail = MediaThumbnail.create(media=data.media[0], image=image, offset=30)
    MomentRecommendation.create(
        movie=data.movies[0], media=data.media[0], thumbnail=thumbnail,
        offset_seconds=30, rank=1, strategy="test", reason="test",
        generated_at=datetime(2026, 9, 13),
    )
    response = MomentRecommendationService.list_items().model_dump(mode="json")
    assert response["total"] == 1
    _assert_media_payload([item["movie"] for item in response["items"]], data)


def test_movie_list_api_serializes_media(client, account_user, media_movies):
    token = client.post("/auth/tokens", json={"username": "account", "password": "password123"}).json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    for path in ["/movies", f"/movies?actor_id={media_movies.actor.id}", "/movies/latest"]:
        response = client.get(path, headers=headers)
        assert response.status_code == 200
        _assert_media_payload(response.json()["items"], media_movies)

@pytest.mark.parametrize("resolution, expected", [
    ("4K", ["RES-0", "RES-3"]), ("1080P", ["RES-1"]), ("8K", ["RES-2"]),
])
def test_movie_and_playlist_resolution_use_highest_valid_media(test_db, resolution, expected):
    library = MediaLibrary.create(name="Resolution", provider_key="not-installed")
    playlist = Playlist.create(name="Resolution")
    for index, values in enumerate([
        ["1920x1080", "3840x2160"], ["1920x1080"], ["3840x2160", "7680x4320"],
        ["3840x2160"], [None], ["unknown"], [],
    ]):
        movie = Movie.create(movie_number=f"RES-{index}", title="Resolution")
        PlaylistMovie.create(playlist=playlist, movie=movie)
        for i, value in enumerate(values):
            Media.create(movie=movie, library=library, file_name=f"{index}-{i}.mp4", resolution=value)
    Media.create(movie="RES-1", library=library, file_name="invalid.mp4", resolution="7680x4320", valid=False)
    for list_movies in [
        partial(MovieQueryService.list_movies, sort="release_date:asc"),
        partial(PlaylistService.list_playlist_movies, playlist.id, sort="release_date:asc"),
    ]:
        result = list_movies(resolution=resolution, page_size=1)
        assert result.total == len(expected)
        numbers = [result.items[0].movie_number]
        for page in range(2, len(expected) + 1):
            numbers.extend(item.movie_number for item in list_movies(resolution=resolution, page=page, page_size=1).items)
        assert sorted(numbers) == expected
    options = PlaylistService.list_playlist_resolutions(playlist.id)
    assert {option.resolution: option.count for option in options} == {"4K": 2, "1080P": 1, "8K": 1}


@pytest.mark.parametrize("values, expected", [
    (["8192x4096"], "8K"),
    (["7680x3840"], "8K"),
    (["7679x4320"], "4K"),
    (["4096x1716"], "4K"),
    (["4096x2048"], "4K"),
    (["3840x1920"], "4K"),
    (["3840x1600"], "4K"),
    (["3839x2160"], "2K"),
    (["2560x1440"], "2K"),
    (["1920x1080"], "1080P"),
    (["1280x720"], "720P"),
    (["854x480"], "480P"),
    (["640x360"], "360P"),
    (["7680x3840", "4096x4096"], "8K"),
    (["0x4320", "8192x0", "bad"], None),
])
def test_resolution_width_tiers_match_filters_and_playlist_options(test_db, values, expected):
    library = MediaLibrary.create(name="Width tiers", provider_key="not-installed")
    playlist = Playlist.create(name="Width tiers")
    movie = Movie.create(movie_number="WIDTH-1", title="Width tiers")
    PlaylistMovie.create(playlist=playlist, movie=movie)
    for index, value in enumerate(values):
        Media.create(movie=movie, library=library, file_name=f"{index}.mp4", resolution=value)
    Media.create(movie=movie, library=library, file_name="invalid.mp4", resolution="15360x8640", valid=False)
    for resolution in ["8K", "4K", "2K", "1080P", "720P", "480P", "360P"]:
        for list_movies in [MovieQueryService.list_movies, partial(PlaylistService.list_playlist_movies, playlist.id)]:
            result = list_movies(resolution=resolution)
            assert [item.movie_number for item in result.items] == (["WIDTH-1"] if resolution == expected else [])
    options = PlaylistService.list_playlist_resolutions(playlist.id)
    assert {option.resolution: option.count for option in options} == ({expected: 1} if expected else {})
