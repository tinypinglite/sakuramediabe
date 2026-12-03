from contextlib import contextmanager
from datetime import date, datetime, timedelta
from itertools import pairwise

import pytest

from src.config.config import settings
from src.i18n.locale import LanguageState, reset_language_state, set_language_state
from src.model import (
    PLAYLIST_KIND_CUSTOM,
    PLAYLIST_KIND_FAVORITES,
    PLAYLIST_KIND_RECENTLY_PLAYED,
    Actor,
    DailyRecommendationExposure,
    DailyRecommendationItem,
    Media,
    MediaClip,
    MediaLibrary,
    MediaProgress,
    Movie,
    MovieActor,
    MovieRating,
    MovieSeries,
    MovieTag,
    Playlist,
    PlaylistMovie,
    Tag,
)
from src.service.discovery import daily_recommendation_service, recommendation_service
from src.service.discovery.qdrant_movie_similarity_store import (
    MovieSimilaritySearchHit,
    MovieSimilarityUnavailableError,
)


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


def test_load_taste_signals_recent_seed_ids_filters_ineligible_and_keeps_order(
    test_db,
):
    from src.service.discovery._taste_signals import load_taste_signals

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

    signals = load_taste_signals(
        {oldest.id, middle.id, newest.id, blacklisted.id, collection.id}
    )

    assert signals.recent_seed_ids == [newest.id, middle.id, oldest.id]


def test_pure_pg_tag_and_context_affinity_work_when_qdrant_disabled(
    test_db, monkeypatch
):
    monkeypatch.setattr(settings.qdrant, "enabled", False)
    monkeypatch.setattr(
        recommendation_service,
        "search_similar_movies",
        lambda *args, **kwargs: pytest.fail("Qdrant should not be queried when disabled"),
    )

    favorites = Playlist.create(kind=PLAYLIST_KIND_FAVORITES, name="收藏")
    custom = Playlist.create(kind=PLAYLIST_KIND_CUSTOM, name="自建")
    series = MovieSeries.create(name="纯PG精品系列")

    seed_actress = _create_actor("种子女优")
    subscribed_actress = _create_actor("已订阅女优", is_subscribed=True)
    new_actress = _create_actor("新面孔女优")
    other_actress = _create_actor("路人女优")

    seed_fav = Movie.create(
        movie_number="PG-SEED-1",
        title="seed-fav",
        series=series,
        director_name="名导A",
        maker_name="厂商A",
        heat=10,
    )
    seed_clip = Movie.create(
        movie_number="PG-SEED-2",
        title="seed-clip",
        director_name="名导A",
        maker_name="厂商A",
        heat=10,
    )
    PlaylistMovie.create(playlist=favorites, movie=seed_fav)
    PlaylistMovie.create(playlist=custom, movie=seed_clip)
    MediaClip.create(
        movie_number=seed_clip.movie_number,
        start_offset_seconds=0,
        end_offset_seconds=30,
        file_path="clips/pg-seed-2.mp4",
    )
    MovieActor.create(movie=seed_fav, actor=seed_actress)
    MovieActor.create(movie=seed_clip, actor=seed_actress)
    _tag(seed_fav, "剧情")
    _tag(seed_fav, "4K")
    _tag(seed_clip, "剧情")

    strong_match = Movie.create(
        movie_number="PG-MATCH-1",
        title="strong-match",
        series=series,
        director_name="名导A",
        maker_name="厂商A",
        heat=50,
    )
    subscribed_only = Movie.create(
        movie_number="PG-SUB-ONLY",
        title="subscribed-only",
        heat=50,
    )
    tech_tag_only = Movie.create(
        movie_number="PG-TECH-ONLY",
        title="tech-only",
        heat=50,
    )
    MovieActor.create(movie=strong_match, actor=new_actress)
    MovieActor.create(movie=subscribed_only, actor=subscribed_actress)
    MovieActor.create(movie=tech_tag_only, actor=other_actress)
    _tag(strong_match, "剧情")
    _tag(tech_tag_only, "4K")

    stats = daily_recommendation_service.generate_latest_snapshot(
        target_date=date(2026, 12, 4),
        limit=10,
    )
    assert stats["cold_start"] is False

    items = {
        row.movie.movie_number: row
        for row in DailyRecommendationItem.select().join(Movie)
    }
    assert items["PG-MATCH-1"].rank < items["PG-SUB-ONLY"].rank
    assert items["PG-MATCH-1"].rank < items["PG-TECH-ONLY"].rank
    assert items["PG-MATCH-1"].signal_scores["tag_affinity"] > 0
    assert items["PG-MATCH-1"].signal_scores["context_affinity"] > 0
    assert items["PG-MATCH-1"].signal_scores["similarity"] == 0.0
    assert "tag_affinity" in items["PG-MATCH-1"].reason_codes
    assert "context_affinity" in items["PG-MATCH-1"].reason_codes
    assert "similar_recent_play" not in items["PG-MATCH-1"].reason_codes
    # 技术标签 "4K" 被排除，不应触发标签亲和度。
    assert items["PG-TECH-ONLY"].signal_scores["tag_affinity"] == 0.0


def test_seed_actress_compression_prevents_binge_hijacking(test_db, monkeypatch):
    monkeypatch.setattr(settings.qdrant, "enabled", False)
    recent = Playlist.create(kind=PLAYLIST_KIND_RECENTLY_PLAYED, name="最近播放")
    favorites = Playlist.create(kind=PLAYLIST_KIND_FAVORITES, name="收藏")

    binge_actress = _create_actor("刷屏女优")
    diverse_actresses = [_create_actor(f"收藏女优-{i}") for i in range(4)]

    # 刷同一女优 16 部最近播放，权重会被 1/sqrt(16)=0.25 压缩。
    for i in range(16):
        movie = Movie.create(movie_number=f"BINGE-{i:02d}", title=f"binge-{i}", heat=10)
        PlaylistMovie.create(
            playlist=recent,
            movie=movie,
            updated_at=datetime(2026, 12, 1) + timedelta(minutes=i),
        )
        MovieActor.create(movie=movie, actor=binge_actress)
        _tag(movie, "刷屏标签")

    # 4 部不同女优的收藏片，不被同女优压缩，总标签权重应压过被压缩的刷屏标签。
    for i, actress in enumerate(diverse_actresses):
        movie = Movie.create(movie_number=f"FAV-{i:02d}", title=f"fav-{i}", heat=10)
        PlaylistMovie.create(playlist=favorites, movie=movie)
        MovieActor.create(movie=movie, actor=actress)
        _tag(movie, "多元收藏标签")

    cand_binge = Movie.create(movie_number="CAND-BINGE", title="cand-binge", heat=50)
    cand_diverse = Movie.create(movie_number="CAND-DIVERSE", title="cand-diverse", heat=50)
    _tag(cand_binge, "刷屏标签")
    _tag(cand_diverse, "多元收藏标签")
    MovieActor.create(movie=cand_binge, actor=_create_actor("新演员A"))
    MovieActor.create(movie=cand_diverse, actor=_create_actor("新演员B"))

    daily_recommendation_service.generate_latest_snapshot(
        target_date=date(2026, 12, 4),
        limit=10,
    )
    items = {
        row.movie.movie_number: row
        for row in DailyRecommendationItem.select().join(Movie)
    }
    assert items["CAND-DIVERSE"].score > items["CAND-BINGE"].score


def test_hard_diversity_reranking_enforces_actress_series_and_window_caps(
    test_db, monkeypatch
):
    monkeypatch.setattr(settings.qdrant, "enabled", False)
    favorites = Playlist.create(kind=PLAYLIST_KIND_FAVORITES, name="收藏")
    hot_series = MovieSeries.create(name="高分连载系列")

    dominant_actress = _create_actor("霸榜女优", is_subscribed=True)
    seed = Movie.create(movie_number="DIV-SEED", title="seed", heat=10)
    PlaylistMovie.create(playlist=favorites, movie=seed)
    MovieActor.create(movie=seed, actor=dominant_actress)
    _tag(seed, "核心偏好")

    # 霸榜女优有 15 部超高分影片。
    for i in range(15):
        movie = Movie.create(
            movie_number=f"DOM-{i:02d}",
            title=f"dom-{i}",
            heat=1000 - i,
            release_date=datetime(2026, 6, 1) + timedelta(days=i),
        )
        MovieActor.create(movie=movie, actor=dominant_actress)
        _tag(movie, "核心偏好")

    # 同一系列有 6 部不同女优的高分影片。
    for i in range(6):
        actress = _create_actor(f"系列女优-{i}")
        movie = Movie.create(
            movie_number=f"SER-{i:02d}",
            title=f"ser-{i}",
            series=hot_series,
            heat=900 - i,
            release_date=datetime(2026, 5, 1) + timedelta(days=i),
        )
        MovieActor.create(movie=movie, actor=actress)
        _tag(movie, "核心偏好")

    # 另外 35 位不同女优各 1 部普通候选，保证前 40 位有足够多元候选。
    for i in range(35):
        actress = _create_actor(f"多元女优-{i:02d}")
        movie = Movie.create(
            movie_number=f"OTH-{i:02d}",
            title=f"oth-{i}",
            heat=500 - i,
            release_date=datetime(2026, 3, 1) + timedelta(days=i),
        )
        MovieActor.create(movie=movie, actor=actress)
        _tag(movie, "核心偏好")

    daily_recommendation_service.generate_latest_snapshot(
        target_date=date(2026, 12, 4),
        limit=40,
    )
    ranked = list(
        DailyRecommendationItem.select()
        .join(Movie)
        .order_by(DailyRecommendationItem.rank.asc())
    )
    assert len(ranked) == 40

    movie_ids = [row.movie_id for row in ranked]
    actors_by_movie = {}
    for movie_id, actor_id in (
        MovieActor.select(MovieActor.movie, MovieActor.actor)
        .where(MovieActor.movie.in_(movie_ids))
        .tuples()
    ):
        actors_by_movie.setdefault(int(movie_id), []).append(int(actor_id))

    # 前 20 位每女优最多 1 部。
    top20_actress_counts: dict[int, int] = {}
    for row in ranked[:20]:
        for aid in actors_by_movie.get(row.movie_id, []):
            top20_actress_counts[aid] = top20_actress_counts.get(aid, 0) + 1
    assert all(count <= 1 for count in top20_actress_counts.values())

    # 全 40 位每女优最多 3 部、每系列最多 3 部，且同女优两次出现间隔 > 10 位。
    positions_by_actress: dict[int, list[int]] = {}
    series_counts: dict[int, int] = {}
    for idx, row in enumerate(ranked):
        for aid in actors_by_movie.get(row.movie_id, []):
            positions_by_actress.setdefault(aid, []).append(idx)
        if row.movie.series_id is not None:
            series_counts[row.movie.series_id] = (
                series_counts.get(row.movie.series_id, 0) + 1
            )

    assert all(len(positions) <= 3 for positions in positions_by_actress.values())
    assert series_counts.get(hot_series.id, 0) <= 3
    for positions in positions_by_actress.values():
        for prev_pos, next_pos in pairwise(positions):
            assert next_pos - prev_pos > 10


def test_hard_diversity_fallback_fills_small_catalog(test_db, monkeypatch):
    monkeypatch.setattr(settings.qdrant, "enabled", False)
    only_actress = _create_actor("唯一女优")
    for i in range(5):
        movie = Movie.create(movie_number=f"SMALL-{i}", title=f"small-{i}", heat=100 - i)
        MovieActor.create(movie=movie, actor=only_actress)

    stats = daily_recommendation_service.generate_latest_snapshot(
        target_date=date(2026, 12, 4),
        limit=5,
    )
    assert stats["stored_items"] == 5


def test_watched_demotion_covers_recent_playlist_and_unfinished_progress(
    test_db, monkeypatch
):
    monkeypatch.setattr(settings.qdrant, "enabled", False)
    library = MediaLibrary.create(name="watch-lib", provider_key="demo", provider_config={})
    recent = Playlist.create(kind=PLAYLIST_KIND_RECENTLY_PLAYED, name="最近播放")

    target_day = date(2026, 12, 4)
    Movie.create(movie_number="W-UNWATCHED", title="unwatched", heat=100)
    tiny_progress = Movie.create(movie_number="W-TINY", title="tiny", heat=100)
    unfinished_recent = Movie.create(
        movie_number="W-UNFINISHED", title="unfinished", heat=100
    )
    recent_playlist_recent = Movie.create(
        movie_number="W-PLAYLIST-NEW", title="playlist-new", heat=100
    )
    recent_playlist_old = Movie.create(
        movie_number="W-PLAYLIST-OLD", title="playlist-old", heat=100
    )

    m_tiny = Media.create(
        movie=tiny_progress, library=library, file_name="tiny.mp4", duration_seconds=7200
    )
    MediaProgress.create(
        media=m_tiny,
        position_seconds=5,
        last_watched_at=datetime(2026, 12, 3, 12, 0, 0),
    )

    # 未看完但超过 10s 起播阈值，必须触发降权。
    m_unfinished = Media.create(
        movie=unfinished_recent,
        library=library,
        file_name="unfinished.mp4",
        duration_seconds=7200,
    )
    MediaProgress.create(
        media=m_unfinished,
        position_seconds=120,
        last_watched_at=datetime(2026, 12, 2, 12, 0, 0),
    )

    PlaylistMovie.create(
        playlist=recent,
        movie=recent_playlist_recent,
        updated_at=datetime(2026, 12, 1, 10, 0, 0),
    )
    PlaylistMovie.create(
        playlist=recent,
        movie=recent_playlist_old,
        updated_at=datetime(2026, 9, 1, 10, 0, 0),
    )

    daily_recommendation_service.generate_latest_snapshot(
        target_date=target_day,
        limit=10,
    )
    items = {
        row.movie.movie_number: row
        for row in DailyRecommendationItem.select().join(Movie)
    }

    assert items["W-UNWATCHED"].signal_scores["watched_multiplier"] == 1.0
    assert items["W-TINY"].signal_scores["watched_multiplier"] == 1.0
    assert items["W-UNFINISHED"].signal_scores["watched_multiplier"] == 0.30
    assert items["W-PLAYLIST-NEW"].signal_scores["watched_multiplier"] == 0.30
    assert items["W-PLAYLIST-OLD"].signal_scores["watched_multiplier"] == 0.65

    assert items["W-UNWATCHED"].score > items["W-PLAYLIST-OLD"].score
    assert items["W-PLAYLIST-OLD"].score > items["W-UNFINISHED"].score
    assert items["W-UNWATCHED"].score > items["W-PLAYLIST-NEW"].score


def test_optional_movie_rating_boosts_high_and_penalizes_low(test_db, monkeypatch):
    monkeypatch.setattr(settings.qdrant, "enabled", False)
    favorites = Playlist.create(kind=PLAYLIST_KIND_FAVORITES, name="收藏")

    high_seed = Movie.create(movie_number="RATE-HIGH-SEED", title="high-seed", heat=50)
    low_seed = Movie.create(movie_number="RATE-LOW-SEED", title="low-seed", heat=50)
    # 低分片哪怕曾被收藏，也不应继续作为口味种子。
    PlaylistMovie.create(playlist=favorites, movie=low_seed)
    MovieRating.create(movie=high_seed, values={"1": 5}, total_score=5.0)
    MovieRating.create(movie=low_seed, values={"1": 1}, total_score=1.0)
    _tag(high_seed, "高分偏好标签")
    _tag(low_seed, "低分踩雷标签")

    high_match = Movie.create(movie_number="RATE-HIGH-MATCH", title="high-match", heat=50)
    low_match = Movie.create(movie_number="RATE-LOW-MATCH", title="low-match", heat=50)
    _tag(high_match, "高分偏好标签")
    _tag(low_match, "低分踩雷标签")

    daily_recommendation_service.generate_latest_snapshot(
        target_date=date(2026, 12, 4),
        limit=10,
    )
    items = {
        row.movie.movie_number: row
        for row in DailyRecommendationItem.select().join(Movie)
    }

    assert items["RATE-HIGH-MATCH"].score > items["RATE-LOW-MATCH"].score
    assert "high_rated_affinity" in items["RATE-HIGH-MATCH"].reason_codes
    assert items["RATE-LOW-MATCH"].signal_scores["tag_affinity"] == 0.0
    assert items["RATE-LOW-SEED"].signal_scores["rating_multiplier"] == 0.20


def test_exposure_fatigue_same_day_idempotency_and_90_day_purge(test_db, monkeypatch):
    monkeypatch.setattr(settings.qdrant, "enabled", False)
    movie_a = Movie.create(movie_number="EXP-A", title="A", heat=100)
    movie_b = Movie.create(movie_number="EXP-B", title="B", heat=100)

    day_one = date(2026, 12, 4)
    # 写入一条超过 90 天的旧曝光记录（应被清理）和 3 条近 30 天内给 EXP-A 的曝光记录。
    DailyRecommendationExposure.create(
        snapshot_date=day_one - timedelta(days=100),
        movie=movie_b,
        rank=1,
        score=1.0,
    )
    for delta in (1, 5, 10):
        DailyRecommendationExposure.create(
            snapshot_date=day_one - timedelta(days=delta),
            movie=movie_a,
            rank=1,
            score=1.0,
        )

    daily_recommendation_service.generate_latest_snapshot(target_date=day_one, limit=10)
    first_items = {
        row.movie.movie_number: row
        for row in DailyRecommendationItem.select().join(Movie)
    }
    assert first_items["EXP-A"].signal_scores["fatigue_multiplier"] == pytest.approx(0.64)
    assert first_items["EXP-B"].signal_scores["fatigue_multiplier"] == pytest.approx(1.0)
    assert first_items["EXP-B"].score > first_items["EXP-A"].score
    # 超过 90 天的曝光记录已被清理。
    assert (
        DailyRecommendationExposure.select()
        .where(DailyRecommendationExposure.snapshot_date < day_one - timedelta(days=90))
        .count()
        == 0
    )

    # 同日重跑必须幂等：当日曝光记录替换而非累加，fatigue_multiplier 保持不变。
    daily_recommendation_service.generate_latest_snapshot(target_date=day_one, limit=10)
    second_items = {
        row.movie.movie_number: row
        for row in DailyRecommendationItem.select().join(Movie)
    }
    assert second_items["EXP-A"].signal_scores["fatigue_multiplier"] == pytest.approx(0.64)
    assert (
        DailyRecommendationExposure.select()
        .where(DailyRecommendationExposure.snapshot_date == day_one)
        .count()
        == 2
    )


def test_list_items_localizes_reason_texts_and_keeps_legacy_fallback(
    test_db, monkeypatch
):
    monkeypatch.setattr(settings.qdrant, "enabled", False)
    favorites = Playlist.create(kind=PLAYLIST_KIND_FAVORITES, name="收藏")
    seed = Movie.create(movie_number="I18N-SEED", title="seed", heat=20)
    cand = Movie.create(movie_number="I18N-CAND", title="cand", heat=80)
    PlaylistMovie.create(playlist=favorites, movie=seed)
    _tag(seed, "剧情")
    _tag(cand, "剧情")

    daily_recommendation_service.generate_latest_snapshot(
        target_date=date(2026, 12, 4),
        limit=10,
    )

    with _language("zh-CN"):
        zh_page = daily_recommendation_service.list_items()
    with _language("en"):
        en_page = daily_recommendation_service.list_items()

    zh_cand = next(item for item in zh_page.items if item.movie_number == "I18N-CAND")
    en_cand = next(item for item in en_page.items if item.movie_number == "I18N-CAND")
    assert "符合你偏好的标签" in zh_cand.reason_texts
    assert "Matches your favorite tags" in en_cand.reason_texts

    # 未知的旧 reason_code 应平滑回退到库中存储文案。
    legacy_movie = Movie.create(movie_number="I18N-LEGACY", title="legacy")
    DailyRecommendationItem.create(
        snapshot_date=date(2026, 12, 4),
        movie=legacy_movie,
        rank=99,
        score=0.1,
        reason_codes=["legacy_unknown_reason"],
        reason_texts=["历史保留理由"],
        signal_scores={},
        generated_at=datetime(2026, 12, 4, 5, 0, 0),
    )
    with _language("en"):
        legacy_page = daily_recommendation_service.list_items(page_size=50)
    legacy_item = next(
        item for item in legacy_page.items if item.movie_number == "I18N-LEGACY"
    )
    assert legacy_item.reason_texts == ["历史保留理由"]


def test_similarity_signal_applies_when_enabled_and_degrades_on_error(
    test_db, monkeypatch
):
    monkeypatch.setattr(settings.qdrant, "enabled", True)
    favorites = Playlist.create(kind=PLAYLIST_KIND_FAVORITES, name="收藏")
    seed = Movie.create(movie_number="SIM-SEED", title="seed", heat=20)
    hit_movie = Movie.create(movie_number="SIM-HIT", title="hit", heat=50)
    Movie.create(movie_number="SIM-OTHER", title="other", heat=50)
    PlaylistMovie.create(playlist=favorites, movie=seed)

    monkeypatch.setattr(
        recommendation_service,
        "search_similar_movies",
        lambda seed_ids, limit: {
            seed.id: [MovieSimilaritySearchHit(movie_id=hit_movie.id, score=0.9)]
        },
    )
    daily_recommendation_service.generate_latest_snapshot(
        target_date=date(2026, 12, 4),
        limit=10,
    )
    items = {
        row.movie.movie_number: row
        for row in DailyRecommendationItem.select().join(Movie)
    }
    assert items["SIM-HIT"].score > items["SIM-OTHER"].score
    assert items["SIM-HIT"].signal_scores["similarity"] > 0
    assert "similar_recent_play" in items["SIM-HIT"].reason_codes

    # Qdrant 异常时平滑降级为纯 PG 评分，不抛出异常。
    def _raise_unavailable(*args, **kwargs):
        raise MovieSimilarityUnavailableError("qdrant down")

    monkeypatch.setattr(
        recommendation_service, "search_similar_movies", _raise_unavailable
    )
    stats = daily_recommendation_service.generate_latest_snapshot(
        target_date=date(2026, 12, 5),
        limit=10,
    )
    assert stats["stored_items"] == 3
