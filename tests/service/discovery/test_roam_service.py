from contextlib import contextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from src.common.errors import ApiError
from src.config.config import settings
from src.i18n.locale import LanguageState, reset_language_state, set_language_state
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
from src.schema.discovery import RoamRequest, RoamShelfRefreshRequest
from src.service.discovery import roam_service


@pytest.fixture(autouse=True)
def _reset_roam_cache():
    roam_service.clear_era_heat_band_cache()
    yield
    roam_service.clear_era_heat_band_cache()


@contextmanager
def _language(locale: str):
    token = set_language_state(LanguageState(header_language=locale))
    try:
        yield
    finally:
        reset_language_state(token)


def _create_actor(name: str, *, gender: int = 1, is_subscribed: bool = False) -> Actor:
    return Actor.create(name=name, gender=gender, is_subscribed=is_subscribed)


def _tag(movie: Movie, name: str) -> Tag:
    tag, _ = Tag.get_or_create(name=name)
    MovieTag.create(movie=movie, tag=tag)
    return tag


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

    # 构造大量不同新面孔女优的影片，覆盖标签、系列、导演/厂商、历史年份、吃灰可播与小众女优。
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

    # 给前 6 位新面孔女优各再补 3 部片，使其落入小众女优区间（3~20 部）。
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


def test_build_roam_pure_pg_diversity_and_no_qdrant_when_disabled(
    test_db, monkeypatch
):
    _seed_rich_catalog(test_db)
    monkeypatch.setattr(settings.qdrant, "enabled", False)
    monkeypatch.setattr(settings.image_search, "enabled", False)
    monkeypatch.setattr(
        roam_service,
        "get_qdrant_plot_image_store",
        lambda: pytest.fail("Qdrant plot store must not be touched when disabled"),
    )

    response = roam_service.build_roam(
        RoamRequest(
            scope="all",
            exclude_watched=True,
            prefer_new_faces=True,
            shelf_count=6,
            items_per_shelf=8,
            seed=42,
        )
    )

    assert response.seed == 42
    assert response.scope == "all"
    assert len(response.shelves) == 6
    assert all(
        shelf.shelf_type != roam_service.SHELF_TYPE_VISUAL_CROSSOVER
        for shelf in response.shelves
    )

    all_movie_ids: list[int] = []
    global_actress_counts: dict[int, int] = {}

    for shelf in response.shelves:
        assert shelf.items
        assert len(shelf.items) <= 8
        shelf_movie_ids = [item.id for item in shelf.items]
        all_movie_ids.extend(shelf_movie_ids)
        actors_by_movie = roam_service.load_movie_diversity_actor_ids(shelf_movie_ids)
        shelf_actresses: set[int] = set()
        for movie_id in shelf_movie_ids:
            for actor_id in actors_by_movie.get(movie_id, []):
                # 单货架严格一位女优最多 1 部。
                assert actor_id not in shelf_actresses
                shelf_actresses.add(actor_id)
                global_actress_counts[actor_id] = (
                    global_actress_counts.get(actor_id, 0) + 1
                )

    # 跨货架零重复影片，全局每位女优最多 2 部。
    assert len(all_movie_ids) == len(set(all_movie_ids))
    assert all(count <= 2 for count in global_actress_counts.values())


def test_build_roam_playable_scope_filters_movies_and_prioritizes_dusty_library(
    test_db, monkeypatch
):
    _seed_rich_catalog(test_db)
    monkeypatch.setattr(settings.qdrant, "enabled", False)

    response = roam_service.build_roam(
        RoamRequest(
            scope="playable",
            exclude_watched=True,
            prefer_new_faces=True,
            shelf_count=5,
            items_per_shelf=6,
            seed=7,
        )
    )

    assert response.scope == "playable"
    assert response.shelves
    assert response.shelves[0].shelf_type == roam_service.SHELF_TYPE_DUSTY_LIBRARY
    for shelf in response.shelves:
        assert all(item.can_play is True for item in shelf.items)


def test_roam_exclude_watched_covers_playlist_and_unfinished_progress(
    test_db, monkeypatch
):
    monkeypatch.setattr(settings.qdrant, "enabled", False)
    library = MediaLibrary.create(name="w-lib", provider_key="demo", provider_config={})
    recent = Playlist.create(kind=PLAYLIST_KIND_RECENTLY_PLAYED, name="最近播放")
    tag = Tag.create(name="专属测试标签")

    watched_playlist = Movie.create(movie_number="RW-1", title="playlist")
    watched_progress = Movie.create(movie_number="RW-2", title="progress")
    unwatched = Movie.create(movie_number="RW-3", title="unwatched")

    for i, movie in enumerate((watched_playlist, watched_progress, unwatched)):
        MovieTag.create(movie=movie, tag=tag)
        MovieActor.create(movie=movie, actor=_create_actor(f"测试女优-{i}"))

    PlaylistMovie.create(playlist=recent, movie=watched_playlist)
    media = _make_playable(watched_progress, library)
    MediaProgress.create(media=media, position_seconds=45)

    excluded = roam_service.refresh_shelf(
        RoamShelfRefreshRequest(
            shelf_type=roam_service.SHELF_TYPE_TAG_NEW_FACES,
            shelf_key=f"tag_new_faces:{tag.id}",
            exclude_watched=True,
            prefer_new_faces=False,
            items_per_shelf=10,
            seed=1,
        )
    )
    assert [item.movie_number for item in excluded.items] == ["RW-3"]

    included = roam_service.refresh_shelf(
        RoamShelfRefreshRequest(
            shelf_type=roam_service.SHELF_TYPE_TAG_NEW_FACES,
            shelf_key=f"tag_new_faces:{tag.id}",
            exclude_watched=False,
            prefer_new_faces=False,
            items_per_shelf=10,
            seed=1,
        )
    )
    assert {item.movie_number for item in included.items} == {"RW-1", "RW-2", "RW-3"}


def test_roam_prefer_new_faces_excludes_known_and_falls_back_when_empty(
    test_db, monkeypatch
):
    monkeypatch.setattr(settings.qdrant, "enabled", False)
    subscribed = _create_actor("已订阅A", is_subscribed=True)
    fresh = _create_actor("陌生B")
    tag_mixed = Tag.create(name="混合标签")
    tag_only_known = Tag.create(name="仅已知标签")

    m_known = Movie.create(movie_number="NF-KNOWN", title="known")
    m_fresh = Movie.create(movie_number="NF-FRESH", title="fresh")
    m_fallback = Movie.create(movie_number="NF-FALLBACK", title="fallback")

    MovieActor.create(movie=m_known, actor=subscribed)
    MovieActor.create(movie=m_fresh, actor=fresh)
    MovieActor.create(movie=m_fallback, actor=subscribed)

    MovieTag.create(movie=m_known, tag=tag_mixed)
    MovieTag.create(movie=m_fresh, tag=tag_mixed)
    MovieTag.create(movie=m_fallback, tag=tag_only_known)

    strict = roam_service.refresh_shelf(
        RoamShelfRefreshRequest(
            shelf_type=roam_service.SHELF_TYPE_TAG_NEW_FACES,
            shelf_key=f"tag_new_faces:{tag_mixed.id}",
            prefer_new_faces=True,
            items_per_shelf=10,
            seed=1,
        )
    )
    assert [item.movie_number for item in strict.items] == ["NF-FRESH"]

    # 没有任何新面孔时温和回退，避免整架为空。
    fallback = roam_service.refresh_shelf(
        RoamShelfRefreshRequest(
            shelf_type=roam_service.SHELF_TYPE_TAG_NEW_FACES,
            shelf_key=f"tag_new_faces:{tag_only_known.id}",
            prefer_new_faces=True,
            items_per_shelf=10,
            seed=1,
        )
    )
    assert [item.movie_number for item in fallback.items] == ["NF-FALLBACK"]


def test_refresh_shelf_anchor_lock_switch_and_exhausted_fallback(test_db, monkeypatch):
    monkeypatch.setattr(settings.qdrant, "enabled", False)
    data = _seed_rich_catalog(test_db)

    locked = roam_service.refresh_shelf(
        RoamShelfRefreshRequest(
            shelf_type=roam_service.SHELF_TYPE_TAG_NEW_FACES,
            shelf_key=f"tag_new_faces:{data.tag_drama.id}",
            change_anchor=False,
            items_per_shelf=4,
            seed=10,
        )
    )
    assert locked.shelf_key == f"tag_new_faces:{data.tag_drama.id}"
    assert locked.anchor_type == "tag"
    assert locked.anchor_id == data.tag_drama.id

    # 切锚点后应切换到另一个标签。
    switched = roam_service.refresh_shelf(
        RoamShelfRefreshRequest(
            shelf_type=roam_service.SHELF_TYPE_TAG_NEW_FACES,
            shelf_key=f"tag_new_faces:{data.tag_drama.id}",
            change_anchor=True,
            items_per_shelf=4,
            seed=10,
        )
    )
    assert switched.shelf_key != f"tag_new_faces:{data.tag_drama.id}"
    assert switched.anchor_id == data.tag_office.id

    # 锁定的锚点下所有影片均被排除时，自动回退到同类型其他锚点。
    drama_ids = [
        int(mid)
        for (mid,) in MovieTag.select(MovieTag.movie)
        .where(MovieTag.tag == data.tag_drama)
        .tuples()
    ]
    exhausted = roam_service.refresh_shelf(
        RoamShelfRefreshRequest(
            shelf_type=roam_service.SHELF_TYPE_TAG_NEW_FACES,
            shelf_key=f"tag_new_faces:{data.tag_drama.id}",
            change_anchor=False,
            exclude_movie_ids=drama_ids,
            items_per_shelf=4,
            seed=10,
        )
    )
    assert exhausted.shelf_key == f"tag_new_faces:{data.tag_office.id}"
    assert exhausted.items
    assert not ({item.id for item in exhausted.items} & set(drama_ids))


def test_dusty_library_excludes_viewed_and_prefers_oldest_media(test_db, monkeypatch):
    monkeypatch.setattr(settings.qdrant, "enabled", False)
    library = MediaLibrary.create(name="dusty-lib", provider_key="demo", provider_config={})

    oldest = Movie.create(movie_number="DUSTY-OLD", title="old")
    viewed = Movie.create(movie_number="DUSTY-VIEWED", title="viewed")
    invalid = Movie.create(movie_number="DUSTY-INVALID", title="invalid")

    _make_playable(oldest, library, created_at=datetime(2020, 1, 1))
    _make_playable(viewed, library, created_at=datetime(2020, 1, 2))
    _make_playable(invalid, library, created_at=datetime(2019, 1, 1), valid=False)
    ViewHistory.create(entity_type=VIEW_HISTORY_ENTITY_MOVIE, entity_id=viewed.id)

    shelf = roam_service.refresh_shelf(
        RoamShelfRefreshRequest(
            shelf_type=roam_service.SHELF_TYPE_DUSTY_LIBRARY,
            items_per_shelf=4,
            seed=1,
        )
    )
    assert [item.movie_number for item in shelf.items] == ["DUSTY-OLD"]


def test_era_gems_prefers_historical_year_and_uses_p60_p95_band(test_db, monkeypatch):
    monkeypatch.setattr(settings.qdrant, "enabled", False)
    # 当前年放一部片，2021 年放 20 部不同热度片。
    Movie.create(
        movie_number="ERA-CURR",
        title="current",
        release_date=datetime(2026, 6, 1),
        heat=500,
    )
    for i in range(20):
        movie = Movie.create(
            movie_number=f"ERA-2021-{i:02d}",
            title=f"era-{i}",
            release_date=datetime(2021, 5, 1),
            heat=(i + 1) * 10,
        )
        MovieActor.create(movie=movie, actor=_create_actor(f"年代女优-{i}"))

    shelf = roam_service.refresh_shelf(
        RoamShelfRefreshRequest(
            shelf_type=roam_service.SHELF_TYPE_ERA_GEMS,
            items_per_shelf=6,
            seed=3,
        )
    )
    assert shelf.shelf_key == "era_gems:2021"
    assert shelf.anchor_id == 2021
    # 20 部热度 10..200：P60=120, P95=190；抽出的影片热度应落在该区间内。
    assert shelf.items
    for item in shelf.items:
        assert 120 <= item.heat <= 190


def test_niche_actress_filters_count_range_gender_and_subscription(
    test_db, monkeypatch
):
    monkeypatch.setattr(settings.qdrant, "enabled", False)
    niche = _create_actor("小众女优", gender=1, is_subscribed=False)
    too_few = _create_actor("作品太少", gender=1, is_subscribed=False)
    subscribed = _create_actor("已订阅小众", gender=1, is_subscribed=True)
    male = _create_actor("男优", gender=2, is_subscribed=False)

    for i in range(4):
        m = Movie.create(movie_number=f"NA-OK-{i}", title=f"ok-{i}", heat=80 + i)
        MovieActor.create(movie=m, actor=niche)
    for i in range(2):
        m = Movie.create(movie_number=f"NA-FEW-{i}", title=f"few-{i}", heat=90)
        MovieActor.create(movie=m, actor=too_few)
    for i in range(4):
        m = Movie.create(movie_number=f"NA-SUB-{i}", title=f"sub-{i}", heat=90)
        MovieActor.create(movie=m, actor=subscribed)
    for i in range(4):
        m = Movie.create(movie_number=f"NA-MALE-{i}", title=f"male-{i}", heat=90)
        MovieActor.create(movie=m, actor=male)

    shelf = roam_service.refresh_shelf(
        RoamShelfRefreshRequest(
            shelf_type=roam_service.SHELF_TYPE_NICHE_ACTRESS,
            items_per_shelf=4,
            seed=1,
        )
    )
    assert len(shelf.items) == 1
    assert shelf.items[0].movie_number.startswith("NA-OK-")


def test_visual_crossover_excludes_same_actress_and_degrades_on_qdrant_error(
    test_db, monkeypatch
):
    monkeypatch.setattr(settings.qdrant, "enabled", True)
    monkeypatch.setattr(settings.image_search, "enabled", True)

    favorites = Playlist.create(kind=PLAYLIST_KIND_FAVORITES, name="收藏")
    seed_actress = _create_actor("种子女优")
    cross_actress = _create_actor("跨界女优")

    seed_movie = Movie.create(movie_number="VIS-SEED", title="seed")
    same_actress_hit = Movie.create(movie_number="VIS-SAME", title="same")
    cross_hit = Movie.create(movie_number="VIS-CROSS", title="cross")

    PlaylistMovie.create(playlist=favorites, movie=seed_movie)
    MovieActor.create(movie=seed_movie, actor=seed_actress)
    MovieActor.create(movie=same_actress_hit, actor=seed_actress)
    MovieActor.create(movie=cross_hit, actor=cross_actress)

    plot_img = Image.create(origin="plot/seed.jpg")
    plot_link = MoviePlotImage.create(
        movie=seed_movie,
        image=plot_img,
        image_search_index_status=MoviePlotImage.IMAGE_SEARCH_INDEX_STATUS_SUCCESS,
    )

    fake_store = SimpleNamespace(
        retrieve_vectors=lambda ids: {plot_link.id: [0.5, 0.5]},
        search=lambda vec, limit, exclude_movie_ids=None: [
            SimpleNamespace(movie_id=same_actress_hit.id, score=0.95),
            SimpleNamespace(movie_id=cross_hit.id, score=0.88),
        ],
    )
    monkeypatch.setattr(roam_service, "get_qdrant_plot_image_store", lambda: fake_store)

    shelf = roam_service.refresh_shelf(
        RoamShelfRefreshRequest(
            shelf_type=roam_service.SHELF_TYPE_VISUAL_CROSSOVER,
            items_per_shelf=4,
            seed=1,
        )
    )
    assert [item.movie_number for item in shelf.items] == ["VIS-CROSS"]

    # Qdrant 异常时静默降级返回空货架，不抛 500。
    broken_store = SimpleNamespace(
        retrieve_vectors=lambda ids: (_ for _ in ()).throw(RuntimeError("qdrant down")),
    )
    monkeypatch.setattr(
        roam_service, "get_qdrant_plot_image_store", lambda: broken_store
    )
    degraded = roam_service.refresh_shelf(
        RoamShelfRefreshRequest(
            shelf_type=roam_service.SHELF_TYPE_VISUAL_CROSSOVER,
            items_per_shelf=4,
            seed=1,
        )
    )
    assert degraded.shelf_type == roam_service.SHELF_TYPE_VISUAL_CROSSOVER
    assert degraded.items == []


def test_refresh_shelf_rejects_unknown_shelf_type_and_localizes_titles(
    test_db, monkeypatch
):
    monkeypatch.setattr(settings.qdrant, "enabled", False)
    _seed_rich_catalog(test_db)

    with pytest.raises(ApiError) as exc_info:
        roam_service.refresh_shelf(RoamShelfRefreshRequest(shelf_type="unknown_shelf"))
    assert exc_info.value.status_code == 422
    assert exc_info.value.code == "invalid_roam_filter"

    with _language("zh-CN"):
        zh_shelf = roam_service.refresh_shelf(
            RoamShelfRefreshRequest(
                shelf_type=roam_service.SHELF_TYPE_BLIND_BOX,
                items_per_shelf=4,
                seed=5,
            )
        )
    with _language("en"):
        en_shelf = roam_service.refresh_shelf(
            RoamShelfRefreshRequest(
                shelf_type=roam_service.SHELF_TYPE_BLIND_BOX,
                items_per_shelf=4,
                seed=5,
            )
        )

    assert zh_shelf.title == "随机盲盒"
    assert en_shelf.title == "Surprise blind box"
    assert zh_shelf.subtitle != en_shelf.subtitle


def test_series_creator_and_blind_box_shelf_behaviors(test_db, monkeypatch):
    monkeypatch.setattr(settings.qdrant, "enabled", False)
    series = MovieSeries.create(name="经典系列")
    cover = Image.create(origin="bb/cover.jpg")

    for i in range(5):
        m = Movie.create(
            movie_number=f"SER-BB-{i}",
            title=f"ser-{i}",
            series=series,
            director_name="Studio:Director A",
            maker_name="Maker:One",
            heat=100 + i if i < 3 else 0,
            cover_image=cover if i < 3 else None,
        )
        MovieActor.create(movie=m, actor=_create_actor(f"系列新星-{i}"))

    series_shelf = roam_service.refresh_shelf(
        RoamShelfRefreshRequest(
            shelf_type=roam_service.SHELF_TYPE_SERIES_DEEP_DIVE,
            items_per_shelf=4,
            seed=2,
        )
    )
    assert series_shelf.shelf_key == f"series_deep_dive:{series.id}"
    assert series_shelf.anchor_label == "经典系列"
    assert len(series_shelf.items) == 4

    creator_shelf = roam_service.refresh_shelf(
        RoamShelfRefreshRequest(
            shelf_type=roam_service.SHELF_TYPE_CREATOR_EXPLORE,
            shelf_key="creator_explore:director:Studio:Director A",
            change_anchor=False,
            items_per_shelf=4,
            seed=2,
        )
    )
    assert creator_shelf.anchor_type == "director"
    assert creator_shelf.anchor_label == "Studio:Director A"
    assert len(creator_shelf.items) == 4

    blind_box = roam_service.refresh_shelf(
        RoamShelfRefreshRequest(
            shelf_type=roam_service.SHELF_TYPE_BLIND_BOX,
            items_per_shelf=4,
            seed=2,
        )
    )
    # 3 部有封面且有热度的影片优先排在前面。
    assert {item.movie_number for item in blind_box.items[:3]} == {
        "SER-BB-0",
        "SER-BB-1",
        "SER-BB-2",
    }

    # 非锚定货架传 change_anchor=True 时不应把自身排除成空货架。
    blind_box_rerolled = roam_service.refresh_shelf(
        RoamShelfRefreshRequest(
            shelf_type=roam_service.SHELF_TYPE_BLIND_BOX,
            shelf_key="blind_box",
            change_anchor=True,
            items_per_shelf=4,
            seed=3,
        )
    )
    assert len(blind_box_rerolled.items) == 4


def test_niche_actress_playable_scope_counts_only_playable_movies(test_db):
    library = MediaLibrary.create(
        name="NichePlayableLib", provider_key="demo", provider_config={}
    )
    # 演员 A：4 部片仅 1 部可播 -> 在 playable 作用域不满足 >= 3 部可播
    actor_mostly_unplayable = _create_actor("仅有1部可播")
    for idx in range(4):
        movie = Movie.create(movie_number=f"NP-A-{idx}", title=f"a-{idx}", heat=900)
        MovieActor.create(movie=movie, actor=actor_mostly_unplayable)
        if idx == 0:
            _make_playable(movie, library, created_at=datetime(2025, 1, 1))

    # 演员 B：3 部片全部可播 -> 满足 playable 作用域 >= 3 部
    actor_playable_niche = _create_actor("全可播小众")
    for idx in range(3):
        movie = Movie.create(movie_number=f"NP-B-{idx}", title=f"b-{idx}", heat=120)
        MovieActor.create(movie=movie, actor=actor_playable_niche)
        _make_playable(movie, library, created_at=datetime(2025, 1, 2 + idx))

    shelf = roam_service.refresh_shelf(
        RoamShelfRefreshRequest(
            shelf_type=roam_service.SHELF_TYPE_NICHE_ACTRESS,
            scope="playable",
            items_per_shelf=4,
            seed=11,
        )
    )
    assert [item.movie_number for item in shelf.items]
    assert all(item.movie_number.startswith("NP-B-") for item in shelf.items)


def test_era_gems_ignores_year_9999_without_crashing(test_db):
    Movie.create(
        movie_number="ERA-9999",
        title="future-sentinel",
        release_date=datetime(9999, 12, 31),
        heat=500,
    )
    for idx in range(4):
        movie = Movie.create(
            movie_number=f"ERA-2019-{idx}",
            title=f"old-{idx}",
            release_date=datetime(2019, 3, 1 + idx),
            heat=100 + idx * 20,
        )
        MovieActor.create(movie=movie, actor=_create_actor(f"年代演员-{idx}"))

    shelf = roam_service.refresh_shelf(
        RoamShelfRefreshRequest(
            shelf_type=roam_service.SHELF_TYPE_ERA_GEMS,
            items_per_shelf=4,
            seed=7,
        )
    )
    assert shelf.anchor_id == 2019
    assert len(shelf.items) == 4


def test_qdrant_dense_store_retrieve_vectors_filters_and_normalizes():
    from src.service.discovery.qdrant_plot_image_store import QdrantPlotImageStore

    class _FakeQdrantClient:
        def get_collections(self):
            return SimpleNamespace(
                collections=[
                    SimpleNamespace(name=QdrantPlotImageStore.COLLECTION_NAME)
                ]
            )

        def retrieve(self, *, collection_name, ids, with_vectors, with_payload):
            assert collection_name == QdrantPlotImageStore.COLLECTION_NAME
            assert with_vectors is True
            assert with_payload is False
            return [
                SimpleNamespace(id=10, vector=[0.1, 0.2]),
                SimpleNamespace(id=11, vector={"default": [0.3, 0.4]}),
                SimpleNamespace(id=12, vector=None),
            ]

    store = QdrantPlotImageStore(client=_FakeQdrantClient())
    vectors = store.retrieve_vectors([10, 11, 12, 10])
    assert vectors == {10: [0.1, 0.2], 11: [0.3, 0.4]}
