"""每日推荐快照生成与查询。"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time
from heapq import heappush, heapreplace

from loguru import logger
from peewee import JOIN

from src.common.runtime_time import runtime_now, utc_now_for_db
from src.model import (
    PLAYLIST_KIND_RECENTLY_PLAYED,
    Actor,
    DailyRecommendationItem,
    Movie,
    MovieActor,
    Playlist,
    PlaylistMovie,
    RankingItem,
    get_database,
)
from src.schema.common.pagination import PageResponse
from src.schema.discovery import DailyRecommendationMovieResource
from src.service.catalog.movie_query_service import load_movie_cards_by_ids
from src.service.discovery import recommendation_service
from src.service.discovery.qdrant_movie_similarity_store import (
    MovieSimilarityIndexError,
)
from src.service.helpers import emit_progress, validate_page

DAILY_RECOMMENDATION_LIMIT = 200
RECENT_SEED_LIMIT = 30
SIMILARITY_PER_SEED_LIMIT = 50
RANK_DECAY_WINDOW = 100

REGULAR_WEIGHTS = {
    "similarity": 8 / 19,
    "subscribed_actor": 3 / 19,
    "subscribed_movie": 2 / 19,
    "heat": 4 / 19,
    "ranking": 2 / 19,
}
COLD_START_WEIGHTS = {
    "heat": 11 / 18,
    "ranking": 5 / 18,
    "freshness": 2 / 18,
}

REASON_TEXTS = {
    "similar_recent_play": "与你最近播放的影片相似",
    "subscribed_actor": "包含已订阅演员",
    "subscribed_movie": "你已订阅这部影片",
    "popular_movie": "近期热度较高",
    "ranking_trending": "来自近期榜单",
    "new_release": "较新发布或近期入库",
}


@dataclass(frozen=True, slots=True)
class _CandidateMovie:
    """每日推荐候选的轻量评分输入：只驻留打分所需字段，不持有完整 Movie 模型。

    生成链路（30 万级全库候选）不再把完整 Movie 对象全量加载进内存，
    评分与落库只用 id / heat / release_date / created_at。
    """

    id: int
    heat: int
    release_date: date | datetime | None
    created_at: datetime | None
    is_subscribed: bool = False


@dataclass(frozen=True, slots=True)
class _ScoredRecommendation:
    movie: _CandidateMovie
    score: float
    reason_codes: list[str]
    signal_scores: dict[str, float]


def _normalize(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _rank_decay(rank: int, *, weight: float = 1.0) -> float:
    if rank <= 0 or rank > RANK_DECAY_WINDOW:
        return 0.0
    return max(0.0, (1.0 - ((rank - 1) / RANK_DECAY_WINDOW)) * weight)


def _release_sort_value(movie: _CandidateMovie) -> datetime:
    release_date = movie.release_date
    if release_date is None:
        return datetime.min
    if isinstance(release_date, datetime):
        return release_date
    return datetime.combine(release_date, time.min)


def _load_candidate_movies() -> list[_CandidateMovie]:
    # 全库候选只投影打分所需列，避免 30 万完整 Movie 模型驻留内存（实测峰值 3.9GB）。
    # is_collection 仅用于过滤，不需要进入投影列。
    rows = (
        Movie.select(
            Movie.id,
            Movie.heat,
            Movie.release_date,
            Movie.created_at,
            Movie.is_subscribed,
        )
        .where(Movie.is_collection == False, Movie.is_blacklisted == False)
        .order_by(Movie.id.asc())
        .tuples()
    )
    return [
        _CandidateMovie(
            id=movie_id,
            heat=int(heat or 0),
            release_date=release_date,
            created_at=created_at,
            is_subscribed=bool(is_subscribed),
        )
        for movie_id, heat, release_date, created_at, is_subscribed in rows
    ]


def _load_recent_seed_ids(candidate_ids: set[int]) -> list[int]:
    if not candidate_ids:
        return []
    playlist = Playlist.get_or_none(Playlist.kind == PLAYLIST_KIND_RECENTLY_PLAYED)
    if playlist is None:
        return []
    rows = (
        PlaylistMovie.select(PlaylistMovie.movie)
        .join(Movie, JOIN.INNER, on=(PlaylistMovie.movie == Movie.id))
        .where(
            PlaylistMovie.playlist == playlist,
            Movie.is_collection == False,
            Movie.is_blacklisted == False,
        )
        .order_by(PlaylistMovie.updated_at.desc(), PlaylistMovie.id.desc())
        .limit(RECENT_SEED_LIMIT)
        .tuples()
    )
    return [movie_id for (movie_id,) in rows if movie_id in candidate_ids]


def _load_subscribed_actor_movie_ids(candidate_ids: set[int]) -> set[int]:
    if not candidate_ids:
        return set()
    rows = (
        MovieActor.select(MovieActor.movie)
        .join(Actor, JOIN.INNER, on=(MovieActor.actor == Actor.id))
        .where(Actor.is_subscribed == True)
        .tuples()
    )
    return {movie_id for (movie_id,) in rows if movie_id in candidate_ids}


def _load_similarity_scores(
    seed_ids: Sequence[int], candidate_ids: set[int]
) -> dict[int, float]:
    if not seed_ids or not candidate_ids:
        return {}
    seed_weight_by_id = {
        seed_id: 1.0 - (index / max(len(seed_ids), 1))
        for index, seed_id in enumerate(seed_ids)
    }
    try:
        hits_by_seed_id = recommendation_service.search_similar_movies(
            seed_ids,
            limit=SIMILARITY_PER_SEED_LIMIT,
        )
    except MovieSimilarityIndexError as exc:
        # 每日推荐还有热度、榜单等信号，Qdrant 故障时只跳过相似度信号。
        logger.warning("每日推荐跳过影片相似度信号 detail={}", exc)
        return {}
    scores: dict[int, float] = defaultdict(float)
    for seed_id, hits in hits_by_seed_id.items():
        seed_weight = seed_weight_by_id.get(seed_id, 0.0)
        for hit in hits:
            if hit.movie_id not in candidate_ids:
                continue
            score = _normalize(hit.score * seed_weight)
            scores[hit.movie_id] = max(scores[hit.movie_id], score)
    return dict(scores)


def _load_heat_scores(movies: Sequence[_CandidateMovie]) -> dict[int, float]:
    positive_heats = sorted(movie.heat for movie in movies if movie.heat > 0)
    if not positive_heats:
        return {}
    index = max(0, math.ceil(len(positive_heats) * 0.95) - 1)
    heat_ref = max(float(positive_heats[index]), 1.0)
    return {
        movie.id: _normalize(movie.heat / heat_ref)
        for movie in movies
        if movie.heat > 0
    }


def _load_ranking_scores(candidate_ids: set[int]) -> dict[int, float]:
    if not candidate_ids:
        return {}
    period_weights = {"daily": 1.0, "weekly": 0.7, "monthly": 0.4, "": 0.7}
    scores: dict[int, float] = defaultdict(float)
    rows = RankingItem.select(
        RankingItem.movie, RankingItem.rank, RankingItem.period
    ).tuples()
    for movie_id, rank, period in rows:
        if movie_id not in candidate_ids:
            continue
        weight = period_weights.get((period or "").lower(), 0.5)
        scores[movie_id] = max(
            scores[movie_id],
            _rank_decay(int(rank or 0), weight=weight),
        )
    return dict(scores)


def _build_freshness_scores(movies: Sequence[_CandidateMovie]) -> dict[int, float]:
    if not movies:
        return {}
    ordered = sorted(
        movies,
        key=lambda movie: (
            _release_sort_value(movie),
            movie.created_at or datetime.min,
            movie.id,
        ),
        reverse=True,
    )
    if len(ordered) == 1:
        return {ordered[0].id: 1.0}
    denominator = max(len(ordered) - 1, 1)
    return {
        movie.id: _normalize(1.0 - (index / denominator))
        for index, movie in enumerate(ordered)
    }


def _score_movies(
    movies: Sequence[_CandidateMovie],
    *,
    progress_callback: Callable[[dict], None] | None = None,
    limit: int = DAILY_RECOMMENDATION_LIMIT,
) -> tuple[list[_ScoredRecommendation], dict[str, int | bool]]:
    candidate_ids = {movie.id for movie in movies}
    recent_seed_ids = _load_recent_seed_ids(candidate_ids)
    subscribed_actor_movie_ids = _load_subscribed_actor_movie_ids(candidate_ids)
    # 订阅影片标记已随候选投影加载（Movie.is_subscribed），无需再查一次 30 万行范围。
    subscribed_movie_ids = {movie.id for movie in movies if movie.is_subscribed}
    similarity_scores = _load_similarity_scores(recent_seed_ids, candidate_ids)
    heat_scores = _load_heat_scores(movies)
    ranking_scores = _load_ranking_scores(candidate_ids)
    freshness_scores = _build_freshness_scores(movies)

    has_interest_signal = bool(
        recent_seed_ids or subscribed_actor_movie_ids or subscribed_movie_ids
    )
    has_public_signal = any(
        score > 0
        for score_map in (heat_scores, ranking_scores)
        for score in score_map.values()
    )
    extreme_cold_start = not has_interest_signal and not has_public_signal

    safe_limit = max(int(limit), 0)
    heap: list[tuple[float, datetime, datetime, int, _CandidateMovie]] = []
    progress_stride = max(1, len(movies) // 10)
    for index, movie in enumerate(movies, start=1):
        similarity = _normalize(similarity_scores.get(movie.id, 0.0))
        subscribed_actor = 1.0 if movie.id in subscribed_actor_movie_ids else 0.0
        subscribed_movie = 1.0 if movie.id in subscribed_movie_ids else 0.0
        heat = _normalize(heat_scores.get(movie.id, 0.0))
        ranking = _normalize(ranking_scores.get(movie.id, 0.0))
        freshness = _normalize(freshness_scores.get(movie.id, 0.0))
        if has_interest_signal:
            score = (
                similarity * REGULAR_WEIGHTS["similarity"]
                + subscribed_actor * REGULAR_WEIGHTS["subscribed_actor"]
                + subscribed_movie * REGULAR_WEIGHTS["subscribed_movie"]
                + heat * REGULAR_WEIGHTS["heat"]
                + ranking * REGULAR_WEIGHTS["ranking"]
            )
        elif extreme_cold_start:
            score = freshness
        else:
            score = (
                heat * COLD_START_WEIGHTS["heat"]
                + ranking * COLD_START_WEIGHTS["ranking"]
                + freshness * COLD_START_WEIGHTS["freshness"]
            )

        if safe_limit > 0:
            entry = (
                float(score),
                _release_sort_value(movie),
                movie.created_at or datetime.min,
                movie.id,
                movie,
            )
            if len(heap) < safe_limit:
                heappush(heap, entry)
            elif entry[:4] > heap[0][:4]:
                heapreplace(heap, entry)
        if progress_callback is not None and index % progress_stride == 0:
            logger.info("Daily recommendation scoring {}/{}", index, len(movies))
            emit_progress(
                progress_callback,
                current=index,
                total=len(movies),
                text_key="tasks.daily_recommendation_generate.progress.scoring",
                text_params={"index": index, "total": len(movies)},
            )

    scored: list[_ScoredRecommendation] = []
    for score, _release, _created, _movie_id, movie in heap:
        signal_scores = {
            "similarity": _normalize(similarity_scores.get(movie.id, 0.0)),
            "subscribed_actor": 1.0 if movie.id in subscribed_actor_movie_ids else 0.0,
            "subscribed_movie": 1.0 if movie.id in subscribed_movie_ids else 0.0,
            "heat": _normalize(heat_scores.get(movie.id, 0.0)),
            "ranking": _normalize(ranking_scores.get(movie.id, 0.0)),
            "freshness": _normalize(freshness_scores.get(movie.id, 0.0)),
        }
        reason_codes: list[str] = []
        if signal_scores["similarity"] > 0:
            reason_codes.append("similar_recent_play")
        if signal_scores["subscribed_actor"] > 0:
            reason_codes.append("subscribed_actor")
        if signal_scores["subscribed_movie"] > 0:
            reason_codes.append("subscribed_movie")
        if signal_scores["heat"] > 0:
            reason_codes.append("popular_movie")
        if signal_scores["ranking"] > 0:
            reason_codes.append("ranking_trending")
        if extreme_cold_start or (
            not has_interest_signal and signal_scores["freshness"] > 0
        ):
            reason_codes.append("new_release")
        scored.append(
            _ScoredRecommendation(movie, score, reason_codes, signal_scores)
        )

    scored.sort(
        key=lambda item: (
            item.score,
            _release_sort_value(item.movie),
            item.movie.created_at or datetime.min,
            item.movie.id,
        ),
        reverse=True,
    )
    stats = {
        "cold_start": not has_interest_signal,
        "extreme_cold_start": extreme_cold_start,
        "recent_seed_movies": len(recent_seed_ids),
        "candidate_movies": len(movies),
    }
    return scored, stats


def generate_latest_snapshot(
    target_date: date | None = None,
    limit: int = DAILY_RECOMMENDATION_LIMIT,
    progress_callback: Callable[[dict], None] | None = None,
) -> dict[str, int | str | bool]:
    snapshot_date = target_date or runtime_now().date()
    safe_limit = max(int(limit), 0)
    emit_progress(
        progress_callback,
        current=0,
        total=0,
        text_key="tasks.daily_recommendation_generate.progress.reading_candidates",
    )
    movies = _load_candidate_movies()
    logger.info(
        "Daily recommendation started snapshot_date={} candidate_movies={}",
        snapshot_date.isoformat(),
        len(movies),
    )
    emit_progress(
        progress_callback,
        current=0,
        total=len(movies),
        text_key="tasks.daily_recommendation_generate.progress.candidates_ready",
        text_params={"candidates": len(movies)},
        summary_patch={"candidate_movies": len(movies)},
    )
    scored, score_stats = _score_movies(
        movies,
        progress_callback=progress_callback,
        limit=safe_limit,
    )
    ranked = scored[:safe_limit]

    stats = {
        "snapshot_date": snapshot_date.isoformat(),
        "candidate_movies": int(score_stats["candidate_movies"]),
        "stored_items": len(ranked),
        "cold_start": bool(score_stats["cold_start"]),
        "extreme_cold_start": bool(score_stats["extreme_cold_start"]),
        "recent_seed_movies": int(score_stats["recent_seed_movies"]),
    }
    emit_progress(
        progress_callback,
        current=len(movies),
        total=len(movies),
        text_key="tasks.daily_recommendation_generate.progress.writing_snapshot",
        text_params={"selected": len(ranked)},
        summary_patch=stats,
    )
    generated_at = utc_now_for_db()

    with get_database().atomic():
        DailyRecommendationItem.delete().execute()
        rows = [
            {
                "snapshot_date": snapshot_date,
                "movie": item.movie.id,
                "rank": rank,
                "score": item.score,
                "reason_codes": item.reason_codes,
                "reason_texts": [
                    REASON_TEXTS[code] for code in item.reason_codes if code in REASON_TEXTS
                ],
                "signal_scores": item.signal_scores,
                "generated_at": generated_at,
                "created_at": generated_at,
                "updated_at": generated_at,
            }
            for rank, item in enumerate(ranked, start=1)
        ]
        if rows:
            DailyRecommendationItem.insert_many(rows).execute()

    return stats


def list_items(
    page: int = 1,
    page_size: int = 20,
) -> PageResponse[DailyRecommendationMovieResource]:
    safe_page = int(page)
    safe_page_size = int(page_size)
    validate_page(
        safe_page,
        safe_page_size,
        error_code="invalid_daily_recommendation_filter",
    )
    start = (safe_page - 1) * safe_page_size
    query = (
        DailyRecommendationItem.select()
        .join(Movie)
        .where(Movie.is_blacklisted == False)
    )
    total = query.count()
    rows = list(
        query.order_by(DailyRecommendationItem.rank.asc())
        .offset(start)
        .limit(safe_page_size)
    )
    if not rows:
        return PageResponse[DailyRecommendationMovieResource](
            items=[],
            page=safe_page,
            page_size=safe_page_size,
            total=total,
        )

    movies_by_id = load_movie_cards_by_ids([row.movie_id for row in rows])
    today = runtime_now().date()

    items: list[DailyRecommendationMovieResource] = []
    for row in rows:
        base_resource = movies_by_id.get(row.movie_id)
        if base_resource is None:
            continue
        items.append(
            DailyRecommendationMovieResource.model_validate(
                {
                    **base_resource.model_dump(),
                    "snapshot_date": row.snapshot_date,
                    "generated_at": row.generated_at,
                    "rank": row.rank,
                    "recommendation_score": row.score,
                    "reason_codes": row.reason_codes or [],
                    "reason_texts": row.reason_texts or [],
                    "signal_scores": row.signal_scores or {},
                    "is_stale": row.snapshot_date < today,
                }
            )
        )
    return PageResponse[DailyRecommendationMovieResource](
        items=items,
        page=safe_page,
        page_size=safe_page_size,
        total=total,
    )
