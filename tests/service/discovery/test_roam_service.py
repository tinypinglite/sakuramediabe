import random
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from src.config.config import settings
from src.model import (
    PLAYLIST_KIND_FAVORITES,
    PLAYLIST_KIND_RECENTLY_PLAYED,
    VIEW_HISTORY_ENTITY_MOVIE,
    Actor,
    Image,
    Media,
    MediaLibrary,
    MediaProgress,
    Movie,
    MovieActor,
    MoviePlotImage,
    MovieSeries,
    MovieTag,
    Playlist,
    PlaylistMovie,
    Tag,
    ViewHistory,
)
from src.schema.discovery import RoamRequest
from src.service.discovery import roam_service


@pytest.fixture(autouse=True)
def _reset_roam_cache():
    roam_service.clear_era_heat_band_cache()
    yield
    roam_service.clear_era_heat_band_cache()


def _create_actor(name: str, *, gender: int = 1, is_subscribed: bool = False) -> Actor:
    return Actor.create(name=name, gender=gender, is_subscribed=is_subscribed)


def _make_playable(
    movie: Movie,
    library: MediaLibrary,
    *,
    created_at: datetime | None = None,
    valid: bool = True,
) -> Media:
    return Media.create(
        movie=movie,
        library=library,
        file_name=f"{movie.movie_number}.mp4",
        valid=valid,
        created_at=created_at or datetime(2026, 1, 1),
    )


def _seed_rich_catalog(test_db):
    library = MediaLibrary.create(
        name="roam-lib", provider_key="demo", provider_config={}
    )
    favorites = Playlist.create(kind=PLAYLIST_KIND_FAVORITES, name="收藏")
    recent = Playlist.create(kind=PLAYLIST_KIND_RECENTLY_PLAYED, name="最近播放")

    series_a = MovieSeries.create(name="深潜系列A")
    series_b = MovieSeries.create(name="深潜系列B")
    tag_drama = Tag.create(name="剧情")
    tag_office = Tag.create(name="职场")
    cover = Image.create(origin="roam/cover.jpg")

    subscribed = _create_actor("常看订阅女优", is_subscribed=True)
    seed_movie = Movie.create(
        movie_number="ROAM-SEED-001",
        title="seed",
        series=series_a,
        director_name="名导甲",
        maker_name="厂商甲",
        release_date=datetime(2025, 3, 1),
        heat=100,
        cover_image=cover,
    )
    PlaylistMovie.create(playlist=favorites, movie=seed_movie)
    PlaylistMovie.create(playlist=recent, movie=seed_movie)
    MovieActor.create(movie=seed_movie, actor=subscribed)
    MovieTag.create(movie=seed_movie, tag=tag_drama)

    actresses = [_create_actor(f"新面孔-{i:02d}") for i in range(40)]
    for i, actress in enumerate(actresses):
        year = 2021 if i < 12 else (2022 if i < 24 else 2023)
        series = series_a if i % 4 == 0 else (series_b if i % 4 == 1 else None)
        movie = Movie.create(
            movie_number=f"ROAM-{i:03d}",
            title=f"Roam Movie {i}",
            series=series,
            director_name="名导甲" if i % 3 == 0 else "名导乙",
            maker_name="厂商甲" if i % 2 == 0 else "厂商乙",
            release_date=datetime(year, (i % 12) + 1, 10),
            heat=(i + 1) * 10,
            cover_image=cover,
        )
        MovieActor.create(movie=movie, actor=actress)
        MovieTag.create(movie=movie, tag=tag_drama if i % 2 == 0 else tag_office)
        if i < 16:
            _make_playable(
                movie,
                library,
                created_at=datetime(2024, 1, 1) + timedelta(days=i),
            )

    for idx in range(6):
        actress = actresses[idx]
        for extra in range(3):
            extra_movie = Movie.create(
                movie_number=f"NICHE-{idx}-{extra}",
                title=f"Niche {idx}-{extra}",
                release_date=datetime(2020, 5, 1 + extra),
                heat=200 + idx * 10 + extra,
                cover_image=cover,
            )
            MovieActor.create(movie=extra_movie, actor=actress)
            MovieTag.create(movie=extra_movie, tag=tag_office)
            if idx < 3 and extra == 0:
                _make_playable(
                    extra_movie,
                    library,
                    created_at=datetime(2025, 1, 1) + timedelta(days=idx),
                )

    return SimpleNamespace(
        library=library,
        favorites=favorites,
        recent=recent,
        subscribed=subscribed,
        seed_movie=seed_movie,
        series_a=series_a,
        series_b=series_b,
        tag_drama=tag_drama,
        tag_office=tag_office,
        actresses=actresses,
    )


def test_build_roam_interleaves_diverse_sources_and_caps_actresses(test_db, monkeypatch):
    monkeypatch.setattr(settings.qdrant, "enabled", False)
    _seed_rich_catalog(test_db)

    res = roam_service.build_roam(RoamRequest(scope="all", limit=24, seed=42))
    assert res.seed == 42
    assert res.scope == "all"
    assert len(res.items) == 24
    assert res.has_more is True

    movie_ids = [item.id for item in res.items]
    assert len(movie_ids) == len(set(movie_ids))

    source_types = {item.source_type for item in res.items}
    assert len(source_types) >= 4

    # 每个女优在单批漫游结果里最多出现 GLOBAL_MAX_PER_ACTRESS 次。
    actor_counts: dict[int, int] = {}
    for movie_id, actor_id in (
        MovieActor.select(MovieActor.movie, MovieActor.actor)
        .where(MovieActor.movie.in_(movie_ids))
        .tuples()
    ):
        actor_counts[int(actor_id)] = actor_counts.get(int(actor_id), 0) + 1
    assert all(count <= roam_service.GLOBAL_MAX_PER_ACTRESS for count in actor_counts.values())


def test_build_roam_playable_scope_and_dusty_library(test_db, monkeypatch):
    monkeypatch.setattr(settings.qdrant, "enabled", False)
    data = _seed_rich_catalog(test_db)

    # 把 ROAM-000 标记已看，把 ROAM-001 标记最近浏览：吃灰存货里都不应出现。
    viewed_movie = Movie.get(Movie.movie_number == "ROAM-001")
    ViewHistory.create(
        entity_type=VIEW_HISTORY_ENTITY_MOVIE,
        entity_id=viewed_movie.id,
        viewed_at=datetime(2026, 2, 1),
    )
    watched_movie = Movie.get(Movie.movie_number == "ROAM-000")
    watched_media = Media.get(Media.movie == watched_movie.movie_number)
    MediaProgress.create(media=watched_media, position_seconds=120, duration_seconds=3600)

    res = roam_service.build_roam(RoamRequest(scope="playable", limit=12, seed=7))
    assert len(res.items) == 12
    assert all(item.can_play is True for item in res.items)
    assert watched_movie.id not in {item.id for item in res.items}

    dusty_ids = {
        item.id
        for item in res.items
        if item.source_type == roam_service.SOURCE_DUSTY_LIBRARY
    }
    assert dusty_ids
    assert viewed_movie.id not in dusty_ids
    assert data.seed_movie.id not in dusty_ids


def test_build_roam_auto_relaxes_when_all_playable_movies_watched(test_db, monkeypatch):
    monkeypatch.setattr(settings.qdrant, "enabled", False)
    library = MediaLibrary.create(
        name="small-lib", provider_key="demo", provider_config={}
    )
    for i in range(6):
        actress = _create_actor(f"已看女优-{i}")
        movie = Movie.create(movie_number=f"WATCHED-{i}", title=f"Watched {i}", heat=20)
        MovieActor.create(movie=movie, actor=actress)
        media = _make_playable(movie, library)
        MediaProgress.create(media=media, position_seconds=300, duration_seconds=3600)

    res = roam_service.build_roam(RoamRequest(scope="playable", limit=6, seed=11))
    assert len(res.items) == 6
    assert all(item.can_play is True for item in res.items)


def test_build_roam_session_dedup_excludes_previous_page_movies(test_db, monkeypatch):
    monkeypatch.setattr(settings.qdrant, "enabled", False)
    _seed_rich_catalog(test_db)

    page1 = roam_service.build_roam(RoamRequest(scope="all", limit=16, seed=10))
    page1_ids = {item.id for item in page1.items}
    assert len(page1_ids) == 16

    page2 = roam_service.build_roam(
        RoamRequest(
            scope="all",
            limit=16,
            seed=20,
            exclude_movie_ids=sorted(page1_ids),
        )
    )
    page2_ids = {item.id for item in page2.items}
    assert len(page2_ids) == 16
    assert page1_ids.isdisjoint(page2_ids)


def test_build_roam_cold_start_and_no_qdrant_isolation(test_db, monkeypatch):
    monkeypatch.setattr(settings.qdrant, "enabled", False)
    monkeypatch.setattr(settings.image_search, "enabled", False)

    def _forbid_qdrant():
        raise AssertionError("Qdrant should not be touched when image search is disabled")

    monkeypatch.setattr(roam_service, "get_qdrant_plot_image_store", _forbid_qdrant)

    for i in range(12):
        actress = _create_actor(f"冷启女优-{i}")
        movie = Movie.create(
            movie_number=f"COLD-{i:02d}",
            title=f"Cold {i}",
            release_date=datetime(2021, 1, 1 + i),
            heat=10 + i * 5,
        )
        MovieActor.create(movie=movie, actor=actress)

    res = roam_service.build_roam(RoamRequest(scope="all", limit=10, seed=5))
    assert len(res.items) == 10
    assert all(
        item.source_type != roam_service.SOURCE_VISUAL_CROSSOVER for item in res.items
    )


def test_build_roam_optional_visual_crossover_is_deterministic(test_db, monkeypatch):
    monkeypatch.setattr(settings.qdrant, "enabled", True)
    monkeypatch.setattr(settings.image_search, "enabled", True)

    favorites = Playlist.create(kind=PLAYLIST_KIND_FAVORITES, name="收藏")
    seed_actor = _create_actor("种子女优")
    seed_movie = Movie.create(movie_number="VIS-SEED", title="seed", heat=50)
    PlaylistMovie.create(playlist=favorites, movie=seed_movie)
    MovieActor.create(movie=seed_movie, actor=seed_actor)
    plot_img = Image.create(origin="plot/seed.jpg")
    seed_plot = MoviePlotImage.create(
        movie=seed_movie,
        image=plot_img,
        image_search_index_status=MoviePlotImage.IMAGE_SEARCH_INDEX_STATUS_SUCCESS,
    )

    candidate_ids: list[int] = []
    for i in range(6):
        actor = _create_actor(f"跨界女优-{i}")
        movie = Movie.create(movie_number=f"VIS-CAND-{i}", title=f"cand {i}", heat=30)
        MovieActor.create(movie=movie, actor=actor)
        candidate_ids.append(int(movie.id))

    class _FakePlotStore:
        def retrieve_vectors(self, point_ids):
            return {int(pid): [1.0, 0.0] for pid in point_ids if int(pid) == seed_plot.id}

        def search(self, vector, *, limit, exclude_movie_ids=None):
            return [
                SimpleNamespace(movie_id=mid, score=0.95 - idx * 0.01)
                for idx, mid in enumerate(candidate_ids)
            ]

    monkeypatch.setattr(roam_service, "get_qdrant_plot_image_store", lambda: _FakePlotStore())

    first = roam_service.build_roam(RoamRequest(scope="all", limit=6, seed=77))
    second = roam_service.build_roam(RoamRequest(scope="all", limit=6, seed=77))
    assert [item.id for item in first.items] == [item.id for item in second.items]
    assert any(
        item.source_type == roam_service.SOURCE_VISUAL_CROSSOVER for item in first.items
    )


def test_niche_actress_playable_scope_counts_only_playable_movies(test_db, monkeypatch):
    monkeypatch.setattr(settings.qdrant, "enabled", False)
    library = MediaLibrary.create(
        name="niche-playable-lib", provider_key="demo", provider_config={}
    )
    mostly_unplayable = _create_actor("大多不可播女优")
    for idx in range(5):
        movie = Movie.create(movie_number=f"NP-UNP-{idx}", title=f"u {idx}", heat=999)
        MovieActor.create(movie=movie, actor=mostly_unplayable)
        if idx == 0:
            _make_playable(movie, library)

    truly_playable_niche = _create_actor("真可播小众女优")
    for idx in range(4):
        movie = Movie.create(movie_number=f"NP-OK-{idx}", title=f"ok {idx}", heat=50)
        MovieActor.create(movie=movie, actor=truly_playable_niche)
        _make_playable(movie, library)

    hot_playable_niche = _create_actor("高热可播小众女优")
    for idx in range(4):
        movie = Movie.create(movie_number=f"NP-HOT-{idx}", title=f"hot {idx}", heat=800)
        MovieActor.create(movie=movie, actor=hot_playable_niche)
        _make_playable(movie, library)

    pool = roam_service._niche_actress_pool("playable")
    pool_ids = [actor_id for actor_id, _ in pool]
    assert int(truly_playable_niche.id) in pool_ids
    assert int(hot_playable_niche.id) in pool_ids
    assert int(mostly_unplayable.id) not in pool_ids
    assert pool_ids.index(int(hot_playable_niche.id)) < pool_ids.index(
        int(truly_playable_niche.id)
    )


def _make_roam_ctx(*, scope: str = "all", bucket_limit: int = 6, seed: int = 1):
    return roam_service._RoamContext(
        scope=scope,
        exclude_watched=True,
        prefer_new_faces=True,
        bucket_limit=bucket_limit,
        rng=random.Random(seed),
        taste=roam_service.load_taste_signals(),
        session_excluded_movie_ids=set(),
        global_used_movie_ids=set(),
        global_actress_counts=defaultdict(int),
        used_bucket_keys=set(),
    )


def test_tag_new_faces_prioritizes_higher_heat_and_handles_zero_heat_catalog(
    test_db, monkeypatch
):
    monkeypatch.setattr(settings.qdrant, "enabled", False)
    tag = Tag.create(name="剧情")

    cold_ids: set[int] = set()
    hot_ids: set[int] = set()
    for idx in range(30):
        actress = _create_actor(f"冷门女优-{idx}")
        movie = Movie.create(movie_number=f"TAG-COLD-{idx:02d}", title=f"cold {idx}", heat=0)
        MovieActor.create(movie=movie, actor=actress)
        MovieTag.create(movie=movie, tag=tag)
        cold_ids.add(int(movie.id))

    for idx in range(8):
        actress = _create_actor(f"高热女优-{idx}")
        movie = Movie.create(movie_number=f"TAG-HOT-{idx:02d}", title=f"hot {idx}", heat=5000 + idx)
        MovieActor.create(movie=movie, actor=actress)
        MovieTag.create(movie=movie, tag=tag)
        hot_ids.add(int(movie.id))

    hot_hits = 0
    total_picks = 0
    for seed in range(1, 9):
        bucket = roam_service._build_tag_new_faces_bucket(_make_roam_ctx(bucket_limit=6, seed=seed))
        assert bucket is not None
        hot_hits += sum(1 for movie_id in bucket.movie_ids if movie_id in hot_ids)
        total_picks += len(bucket.movie_ids)
    # 有热度数据时高热影片应明显占优，而非被 30 部零热度影片淹没。
    assert hot_hits / total_picks >= 0.75

    # 无热度部署（全表 heat=0）应自动退化为均匀采样，不报错也不返回空结果。
    Movie.update(heat=0).execute()
    res = roam_service.build_roam(RoamRequest(scope="all", limit=12, seed=9))
    assert len(res.items) == 12
    assert any(item.id in cold_ids for item in res.items)


def test_era_gems_keeps_top_blockbusters_while_filtering_bottom_heat(test_db, monkeypatch):
    monkeypatch.setattr(settings.qdrant, "enabled", False)
    heats = [10 * (i + 1) for i in range(19)] + [50000]
    movies_by_heat: dict[int, int] = {}
    for idx, heat in enumerate(heats):
        actress = _create_actor(f"年代女优-{idx}")
        movie = Movie.create(
            movie_number=f"ERA-2021-{idx:02d}",
            title=f"Era {idx}",
            release_date=datetime(2021, (idx % 12) + 1, 5),
            heat=heat,
        )
        MovieActor.create(movie=movie, actor=actress)
        movies_by_heat[heat] = int(movie.id)

    heat_floor = roam_service._get_year_heat_floor("all", 2021, len(heats))
    assert heat_floor == 120

    bottom_ids = {movie_id for heat, movie_id in movies_by_heat.items() if heat < heat_floor}
    blockbuster_id = movies_by_heat[50000]

    saw_blockbuster = False
    for seed in range(1, 9):
        bucket = roam_service._build_era_gems_bucket(_make_roam_ctx(bucket_limit=6, seed=seed))
        assert bucket is not None
        assert set(bucket.movie_ids).isdisjoint(bottom_ids)
        if blockbuster_id in bucket.movie_ids:
            saw_blockbuster = True
    assert saw_blockbuster is True


def test_dusty_library_balances_heat_weight_with_oldest_age(test_db, monkeypatch):
    monkeypatch.setattr(settings.qdrant, "enabled", False)
    library = MediaLibrary.create(
        name="dusty-heat-lib", provider_key="demo", provider_config={}
    )
    cold_oldest_ids: set[int] = set()
    hot_dusty_ids: set[int] = set()

    for idx in range(10):
        actress = _create_actor(f"老冷门女优-{idx}")
        movie = Movie.create(movie_number=f"DUSTY-COLD-{idx:02d}", title=f"cold {idx}", heat=0)
        MovieActor.create(movie=movie, actor=actress)
        _make_playable(movie, library, created_at=datetime(2024, 1, 1) + timedelta(days=idx))
        cold_oldest_ids.add(int(movie.id))

    for idx in range(10):
        actress = _create_actor(f"老高热女优-{idx}")
        movie = Movie.create(movie_number=f"DUSTY-HOT-{idx:02d}", title=f"hot {idx}", heat=8000)
        MovieActor.create(movie=movie, actor=actress)
        _make_playable(movie, library, created_at=datetime(2024, 1, 11) + timedelta(days=idx))
        hot_dusty_ids.add(int(movie.id))

    bucket = roam_service._build_dusty_library_bucket(
        _make_roam_ctx(scope="playable", bucket_limit=6, seed=3)
    )
    assert bucket is not None
    assert len(bucket.movie_ids) == 6
    assert sum(1 for movie_id in bucket.movie_ids if movie_id in hot_dusty_ids) >= 4

    # 全无热度时退化为越早入库越优先。
    Movie.update(heat=0).execute()
    zero_bucket = roam_service._build_dusty_library_bucket(
        _make_roam_ctx(scope="playable", bucket_limit=6, seed=3)
    )
    assert zero_bucket is not None
    assert len(zero_bucket.movie_ids) == 6
    assert sum(1 for movie_id in zero_bucket.movie_ids if movie_id in cold_oldest_ids) >= 4


def test_year_counts_skips_year_9999_without_datetime_overflow(test_db, monkeypatch):
    monkeypatch.setattr(settings.qdrant, "enabled", False)
    Movie.create(movie_number="Y9999-1", title="overflow guard", release_date=datetime(9999, 12, 31))
    Movie.create(movie_number="Y2021-1", title="valid year", release_date=datetime(2021, 6, 1))

    counts = roam_service._year_counts("all")
    assert 9999 not in counts
    assert counts[2021] == 1


def test_qdrant_dense_vector_store_retrieve_vectors(monkeypatch):
    from src.service.discovery.qdrant_plot_image_store import QdrantPlotImageStore

    store = QdrantPlotImageStore()
    fake_records = [
        SimpleNamespace(id=10, vector=[0.1, 0.2]),
        SimpleNamespace(id=11, vector={"default": [0.3, 0.4]}),
        SimpleNamespace(id=12, vector=None),
    ]
    fake_client = SimpleNamespace(retrieve=lambda **kwargs: fake_records)

    @contextmanager
    def _borrow():
        yield fake_client

    monkeypatch.setattr(store._conn, "borrow_client", _borrow)

    vectors = store.retrieve_vectors([10, 11, 12])
    assert vectors == {10: [0.1, 0.2], 11: [0.3, 0.4]}
    assert store.retrieve_vectors([]) == {}
