"""每日推荐快照生成与查询。"""

from __future__ import annotations

import math
from collections import defaultdict, deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from heapq import heappush, heapreplace

from loguru import logger
from peewee import JOIN, fn

from src.common.runtime_time import runtime_now, utc_now_for_db
from src.config.optional_services import movie_similarity_enabled
from src.i18n import DEFAULT_LANGUAGE, translate
from src.model import (
    DailyRecommendationExposure,
    DailyRecommendationItem,
    Movie,
    MovieActor,
    MovieTag,
    RankingItem,
    get_database,
)
from src.schema.common.pagination import PageResponse
from src.schema.discovery import DailyRecommendationMovieResource
from src.service.catalog.movie_query_service import load_movie_cards_by_ids
from src.service.discovery import recommendation_service
from src.service.discovery._taste_signals import (
    TasteSignals,
    load_movie_diversity_actor_ids,
    load_taste_signals,
    rank_seed_tags,
)
from src.service.discovery.qdrant_movie_similarity_store import (
    MovieSimilarityIndexError,
)
from src.service.helpers import emit_progress, validate_page

DAILY_RECOMMENDATION_LIMIT = 200
TOP_PREFERENCE_TAG_LIMIT = 30
SIMILARITY_SEED_LIMIT = 20
SIMILARITY_MAX_SEEDS_PER_ACTRESS = 2
SIMILARITY_PER_SEED_LIMIT = 50
RANK_DECAY_WINDOW = 100

CONTEXT_SERIES_WEIGHT = 1.0
CONTEXT_DIRECTOR_WEIGHT = 0.6
CONTEXT_MAKER_WEIGHT = 0.4

WATCHED_RECENT_DAYS = 30
WATCHED_RECENT_MULTIPLIER = 0.30
WATCHED_OLDER_MULTIPLIER = 0.65
LOW_RATED_MULTIPLIER = 0.20

EXPOSURE_WINDOW_DAYS = 30
EXPOSURE_RETENTION_DAYS = 90
EXPOSURE_DECAY_PER_HIT = 0.12
EXPOSURE_MAX_DECAY = 0.50

DIVERSITY_POOL_MULTIPLIER = 8
DIVERSITY_MIN_POOL_SIZE = 600
DIVERSITY_TOP_SLOT_LIMIT = 20
DIVERSITY_TOP_SLOT_ACTRESS_CAP = 1
DIVERSITY_GLOBAL_ACTRESS_CAP = 3
DIVERSITY_GLOBAL_SERIES_CAP = 3
DIVERSITY_SLIDING_WINDOW_SIZE = 10

REGULAR_WEIGHTS = {
    "tag_affinity": 0.34,
    "context_affinity": 0.14,
    "actor_affinity": 0.12,
    "heat": 0.22,
    "ranking": 0.10,
    "similarity": 0.08,
}
COLD_START_WEIGHTS = {
    "heat": 11 / 18,
    "ranking": 5 / 18,
    "freshness": 2 / 18,
}


@dataclass(frozen=True, slots=True)
class _CandidateMovie:
    """每日推荐候选的轻量评分输入：只驻留打分所需标量列，不持有完整 Movie 模型。"""

    id: int
    heat: int
    release_date: date | datetime | None
    created_at: datetime | None
    is_subscribed: bool = False
    series_id: int | None = None
    director_name: str | None = None
    maker_name: str | None = None


@dataclass(frozen=True, slots=True)
class _ScoredRecommendation:
    movie: _CandidateMovie
    score: float
    reason_codes: list[str]
    signal_scores: dict[str, float]


def _normalize(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _normalize_p95(raw_scores: dict[int, float]) -> dict[int, float]:
    positive_values = sorted(value for value in raw_scores.values() if value > 0)
    if not positive_values:
        return {}
    index = max(0, math.ceil(len(positive_values) * 0.95) - 1)
    reference = max(float(positive_values[index]), 1e-9)
    return {
        movie_id: _normalize(value / reference)
        for movie_id, value in raw_scores.items()
        if value > 0
    }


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


def _normalize_text_key(value: str | None) -> str:
    return (value or "").strip()


def _is_watched_within_days(
    watched_at: datetime | date | None,
    snapshot_date: date,
    days: int,
) -> bool:
    if watched_at is None:
        return False
    watched_day = watched_at.date() if isinstance(watched_at, datetime) else watched_at
    return watched_day >= snapshot_date - timedelta(days=days)


def _load_candidate_movies() -> list[_CandidateMovie]:
    # 全库候选只投影打分所需标量列，避免 30 万完整 Movie 模型驻留内存。
    rows = (
        Movie.select(
            Movie.id,
            Movie.heat,
            Movie.release_date,
            Movie.created_at,
            Movie.is_subscribed,
            Movie.series,
            Movie.director_name,
            Movie.maker_name,
        )
        .where(Movie.is_collection == False, Movie.is_blacklisted == False)
        .order_by(Movie.id.asc())
        .tuples()
    )
    return [
        _CandidateMovie(
            id=int(movie_id),
            heat=int(heat or 0),
            release_date=release_date,
            created_at=created_at,
            is_subscribed=bool(is_subscribed),
            series_id=int(series_id) if series_id is not None else None,
            director_name=_normalize_text_key(director_name) or None,
            maker_name=_normalize_text_key(maker_name) or None,
        )
        for (
            movie_id,
            heat,
            release_date,
            created_at,
            is_subscribed,
            series_id,
            director_name,
            maker_name,
        ) in rows
    ]


def _load_tag_affinity_scores(
    taste: TasteSignals,
    candidate_ids: set[int],
) -> tuple[dict[int, float], set[int]]:
    """按压缩后的种子标签偏好与局部 IDF 计算候选影片的标签亲和度。"""
    if not taste.compressed_seed_weights or not candidate_ids:
        return {}, set()

    top_tags, high_rated_tag_ids = rank_seed_tags(
        taste.compressed_seed_weights,
        limit=TOP_PREFERENCE_TAG_LIMIT,
        high_rated_ids=taste.high_rated_ids,
    )
    top_tag_ids = [tag_id for tag_id, _, _, _ in top_tags]
    if not top_tag_ids:
        return {}, set()

    # 仅统计 Top 30 偏好标签在有效候选集中的文档频次，避免扫描整张 movie_tag。
    df_rows = (
        MovieTag.select(MovieTag.tag, fn.COUNT(MovieTag.movie))
        .join(Movie, JOIN.INNER, on=(MovieTag.movie == Movie.id))
        .where(
            MovieTag.tag.in_(top_tag_ids),
            Movie.is_collection == False,
            Movie.is_blacklisted == False,
        )
        .group_by(MovieTag.tag)
        .tuples()
    )
    df_by_tag_id = {int(tag_id): int(count) for tag_id, count in df_rows}
    total_candidates = float(len(candidate_ids))
    tag_idf_weights = {
        tag_id: weight * math.log(1.0 + total_candidates / (df_by_tag_id.get(tag_id, 0) + 1.0))
        for tag_id, _name, _count, weight in top_tags
    }

    raw_scores: dict[int, float] = defaultdict(float)
    high_rated_matched_ids: set[int] = set()
    active_high_rated_tags = high_rated_tag_ids & set(top_tag_ids)

    match_rows = (
        MovieTag.select(MovieTag.movie, MovieTag.tag)
        .where(MovieTag.tag.in_(top_tag_ids))
        .tuples()
    )
    for movie_id, tag_id in match_rows:
        mid = int(movie_id)
        if mid not in candidate_ids:
            continue
        tid = int(tag_id)
        raw_scores[mid] += tag_idf_weights[tid]
        if tid in active_high_rated_tags and mid not in taste.high_rated_ids:
            high_rated_matched_ids.add(mid)

    return _normalize_p95(raw_scores), high_rated_matched_ids


def _load_context_affinity_scores(
    movies: Sequence[_CandidateMovie],
    taste: TasteSignals,
) -> tuple[dict[int, float], set[int]]:
    """按系列、导演、厂商计算跨演员的上下文亲和度。"""
    if not taste.compressed_seed_weights or not movies:
        return {}, set()

    series_weights: dict[int, float] = defaultdict(float)
    director_weights: dict[str, float] = defaultdict(float)
    maker_weights: dict[str, float] = defaultdict(float)

    high_rated_series: set[int] = set()
    high_rated_directors: set[str] = set()
    high_rated_makers: set[str] = set()

    for movie in movies:
        weight = taste.compressed_seed_weights.get(movie.id)
        if weight is None:
            continue
        is_high_rated = movie.id in taste.high_rated_ids
        if movie.series_id is not None:
            series_weights[movie.series_id] += weight
            if is_high_rated:
                high_rated_series.add(movie.series_id)
        if movie.director_name:
            director_weights[movie.director_name] += weight
            if is_high_rated:
                high_rated_directors.add(movie.director_name)
        if movie.maker_name:
            maker_weights[movie.maker_name] += weight
            if is_high_rated:
                high_rated_makers.add(movie.maker_name)

    if not (series_weights or director_weights or maker_weights):
        return {}, set()

    raw_scores: dict[int, float] = {}
    high_rated_matched_ids: set[int] = set()
    for movie in movies:
        total = 0.0
        if movie.series_id is not None and movie.series_id in series_weights:
            total += series_weights[movie.series_id] * CONTEXT_SERIES_WEIGHT
        if movie.director_name and movie.director_name in director_weights:
            total += director_weights[movie.director_name] * CONTEXT_DIRECTOR_WEIGHT
        if movie.maker_name and movie.maker_name in maker_weights:
            total += maker_weights[movie.maker_name] * CONTEXT_MAKER_WEIGHT
        if total > 0:
            raw_scores[movie.id] = total
            if movie.id not in taste.high_rated_ids and (
                (movie.series_id is not None and movie.series_id in high_rated_series)
                or (movie.director_name in high_rated_directors)
                or (movie.maker_name in high_rated_makers)
            ):
                high_rated_matched_ids.add(movie.id)

    return _normalize_p95(raw_scores), high_rated_matched_ids


def _load_actor_affinity_scores(
    taste: TasteSignals,
    candidate_ids: set[int],
) -> dict[int, float]:
    """克制地评估常看/已订阅演员信号，防止已订阅演员压过标签和上下文。"""
    if not candidate_ids:
        return {}

    relevant_actor_weights: dict[int, float] = {}
    max_seed_weight = max(taste.seed_actress_weights.values(), default=0.0)

    for actor_id, weight in taste.seed_actress_weights.items():
        taste_norm = _normalize(weight / max_seed_weight) if max_seed_weight > 0 else 0.0
        if actor_id in taste.subscribed_actor_ids:
            relevant_actor_weights[actor_id] = _normalize(0.40 + 0.60 * taste_norm)
        else:
            relevant_actor_weights[actor_id] = _normalize(0.85 * taste_norm)

    for actor_id in taste.subscribed_actor_ids:
        relevant_actor_weights.setdefault(actor_id, 0.65)

    if not relevant_actor_weights:
        return {}

    scores: dict[int, float] = defaultdict(float)
    rows = (
        MovieActor.select(MovieActor.movie, MovieActor.actor)
        .where(MovieActor.actor.in_(list(relevant_actor_weights)))
        .tuples()
    )
    for movie_id, actor_id in rows:
        mid = int(movie_id)
        if mid not in candidate_ids:
            continue
        scores[mid] = max(scores[mid], relevant_actor_weights[int(actor_id)])
    return dict(scores)


def _select_similarity_seeds(taste: TasteSignals) -> list[int]:
    """选取用于 Qdrant 相似度查询的种子：按女优去重（每位女优最多 2 部），总计最多 20 部。"""
    if not taste.raw_seed_weights:
        return []

    recent_order = {
        movie_id: index for index, movie_id in enumerate(taste.recent_seed_ids)
    }
    ordered_seeds = sorted(
        taste.raw_seed_weights.keys(),
        key=lambda movie_id: (
            1 if movie_id in taste.high_rated_ids else 0,
            taste.raw_seed_weights[movie_id],
            -recent_order.get(movie_id, len(recent_order) + 1),
            movie_id,
        ),
        reverse=True,
    )

    selected: list[int] = []
    actress_seed_counts: dict[int, int] = defaultdict(int)
    for movie_id in ordered_seeds:
        if len(selected) >= SIMILARITY_SEED_LIMIT:
            break
        actor_ids = taste.seed_movie_actresses.get(movie_id, [])
        if any(
            actress_seed_counts[actor_id] >= SIMILARITY_MAX_SEEDS_PER_ACTRESS
            for actor_id in actor_ids
        ):
            continue
        selected.append(movie_id)
        for actor_id in actor_ids:
            actress_seed_counts[actor_id] += 1
    return selected


def _load_similarity_scores(
    taste: TasteSignals,
    candidate_ids: set[int],
) -> tuple[dict[int, float], set[int]]:
    if not movie_similarity_enabled() or not candidate_ids:
        return {}, set()
    seed_ids = _select_similarity_seeds(taste)
    if not seed_ids:
        return {}, set()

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
        # 每日推荐具备完整的纯 PG 信号，Qdrant 故障时跳过相似度并重归一化权重。
        logger.warning("每日推荐跳过影片相似度信号 detail={}", exc)
        return {}, set()

    scores: dict[int, float] = defaultdict(float)
    high_rated_matched_ids: set[int] = set()
    for seed_id, hits in hits_by_seed_id.items():
        seed_weight = seed_weight_by_id.get(seed_id, 0.0)
        is_high_rated_seed = seed_id in taste.high_rated_ids
        for hit in hits:
            if hit.movie_id not in candidate_ids:
                continue
            score = _normalize(hit.score * seed_weight)
            scores[hit.movie_id] = max(scores[hit.movie_id], score)
            if is_high_rated_seed and hit.movie_id not in taste.high_rated_ids:
                high_rated_matched_ids.add(hit.movie_id)
    return dict(scores), high_rated_matched_ids


def _load_heat_scores(movies: Sequence[_CandidateMovie]) -> dict[int, float]:
    return _normalize_p95(
        {movie.id: float(movie.heat) for movie in movies if movie.heat > 0}
    )


def _load_ranking_scores(candidate_ids: set[int]) -> dict[int, float]:
    if not candidate_ids:
        return {}
    period_weights = {"daily": 1.0, "weekly": 0.7, "monthly": 0.4, "": 0.7}
    scores: dict[int, float] = defaultdict(float)
    rows = RankingItem.select(
        RankingItem.movie, RankingItem.rank, RankingItem.period
    ).tuples()
    for movie_id, rank, period in rows:
        mid = int(movie_id)
        if mid not in candidate_ids:
            continue
        weight = period_weights.get((period or "").lower(), 0.5)
        scores[mid] = max(
            scores[mid],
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


def _load_exposure_counts(snapshot_date: date) -> dict[int, int]:
    """统计过去 30 天内（不含当日，保证同日重跑幂等）的推荐曝光次数。"""
    window_start = snapshot_date - timedelta(days=EXPOSURE_WINDOW_DAYS)
    rows = (
        DailyRecommendationExposure.select(
            DailyRecommendationExposure.movie,
            fn.COUNT(DailyRecommendationExposure.id),
        )
        .where(
            DailyRecommendationExposure.snapshot_date >= window_start,
            DailyRecommendationExposure.snapshot_date < snapshot_date,
        )
        .group_by(DailyRecommendationExposure.movie)
        .tuples()
    )
    return {int(movie_id): int(count) for movie_id, count in rows}


def _resolve_active_regular_weights(*, include_similarity: bool) -> dict[str, float]:
    if include_similarity:
        return dict(REGULAR_WEIGHTS)
    active = {
        key: weight
        for key, weight in REGULAR_WEIGHTS.items()
        if key != "similarity"
    }
    total = sum(active.values())
    return {key: weight / total for key, weight in active.items()}


def _rerank_with_diversity(
    pool: Sequence[_ScoredRecommendation],
    *,
    limit: int,
) -> list[_ScoredRecommendation]:
    """硬多样性重排：前 20 位每女优最多 1 部，全榜每女优/每系列最多 3 部，10 位滑窗不重复同女优。"""
    if limit <= 0 or not pool:
        return []

    actors_by_movie_id = load_movie_diversity_actor_ids(
        [item.movie.id for item in pool]
    )
    ranked: list[_ScoredRecommendation] = []
    selected_ids: set[int] = set()
    actress_counts: dict[int, int] = defaultdict(int)
    series_counts: dict[int, int] = defaultdict(int)
    recent_window: deque[set[int]] = deque(maxlen=DIVERSITY_SLIDING_WINDOW_SIZE)

    for item in pool:
        if len(ranked) >= limit:
            break
        slot_index = len(ranked)
        actor_ids = actors_by_movie_id.get(item.movie.id, [])
        max_per_actress = (
            DIVERSITY_TOP_SLOT_ACTRESS_CAP
            if slot_index < DIVERSITY_TOP_SLOT_LIMIT
            else DIVERSITY_GLOBAL_ACTRESS_CAP
        )
        if any(actress_counts[actor_id] >= max_per_actress for actor_id in actor_ids):
            continue
        if actor_ids and any(
            actor_id in window_actors
            for window_actors in recent_window
            for actor_id in actor_ids
        ):
            continue
        series_id = item.movie.series_id
        if series_id is not None and series_counts[series_id] >= DIVERSITY_GLOBAL_SERIES_CAP:
            continue

        ranked.append(item)
        selected_ids.add(item.movie.id)
        for actor_id in actor_ids:
            actress_counts[actor_id] += 1
        recent_window.append(set(actor_ids))
        if series_id is not None:
            series_counts[series_id] += 1

    # 候选库过小时严格约束可能填不满目标条数，按分数顺序补足剩余位次。
    if len(ranked) < limit:
        for item in pool:
            if len(ranked) >= limit:
                break
            if item.movie.id in selected_ids:
                continue
            ranked.append(item)
            selected_ids.add(item.movie.id)

    return ranked


def _movie_multipliers(
    movie_id: int,
    *,
    taste: TasteSignals,
    exposure_counts: dict[int, int],
    snapshot_date: date,
) -> tuple[float, float, float]:
    if movie_id in taste.watched_at_by_movie_id:
        watched_at = taste.watched_at_by_movie_id[movie_id]
        watched_multiplier = (
            WATCHED_RECENT_MULTIPLIER
            if _is_watched_within_days(watched_at, snapshot_date, WATCHED_RECENT_DAYS)
            else WATCHED_OLDER_MULTIPLIER
        )
    else:
        watched_multiplier = 1.0
    rating_multiplier = (
        LOW_RATED_MULTIPLIER if movie_id in taste.low_rated_ids else 1.0
    )
    fatigue_multiplier = 1.0 - min(
        EXPOSURE_MAX_DECAY,
        EXPOSURE_DECAY_PER_HIT * exposure_counts.get(movie_id, 0),
    )
    return watched_multiplier, rating_multiplier, fatigue_multiplier


def _score_movies(
    movies: Sequence[_CandidateMovie],
    *,
    snapshot_date: date,
    progress_callback: Callable[[dict], None] | None = None,
    limit: int = DAILY_RECOMMENDATION_LIMIT,
) -> tuple[list[_ScoredRecommendation], dict[str, int | bool]]:
    candidate_ids = {movie.id for movie in movies}
    taste = load_taste_signals(candidate_ids)

    tag_scores, high_rated_tag_matches = _load_tag_affinity_scores(taste, candidate_ids)
    context_scores, high_rated_context_matches = _load_context_affinity_scores(
        movies, taste
    )
    actor_scores = _load_actor_affinity_scores(taste, candidate_ids)
    similarity_scores, high_rated_sim_matches = _load_similarity_scores(
        taste, candidate_ids
    )
    heat_scores = _load_heat_scores(movies)
    ranking_scores = _load_ranking_scores(candidate_ids)
    exposure_counts = _load_exposure_counts(snapshot_date)

    high_rated_matched_ids = (
        high_rated_tag_matches | high_rated_context_matches | high_rated_sim_matches
    )
    has_interest_signal = bool(
        taste.compressed_seed_weights or actor_scores or similarity_scores
    )
    # freshness 仅在冷启动分流中参与打分，常态跳过 30 万级全库排序与字典分配。
    freshness_scores = {} if has_interest_signal else _build_freshness_scores(movies)
    has_public_signal = any(
        score > 0
        for score_map in (heat_scores, ranking_scores)
        for score in score_map.values()
    )
    extreme_cold_start = not has_interest_signal and not has_public_signal
    active_weights = _resolve_active_regular_weights(
        include_similarity=bool(similarity_scores)
    )

    safe_limit = max(int(limit), 0)
    pool_limit = (
        max(safe_limit * DIVERSITY_POOL_MULTIPLIER, DIVERSITY_MIN_POOL_SIZE)
        if safe_limit > 0
        else 0
    )
    heap: list[
        tuple[float, datetime, datetime, int, _CandidateMovie, tuple[float, float, float]]
    ] = []
    progress_stride = max(1, len(movies) // 10)

    for index, movie in enumerate(movies, start=1):
        tag_affinity = _normalize(tag_scores.get(movie.id, 0.0))
        context_affinity = _normalize(context_scores.get(movie.id, 0.0))
        actor_affinity = _normalize(actor_scores.get(movie.id, 0.0))
        similarity = _normalize(similarity_scores.get(movie.id, 0.0))
        heat = _normalize(heat_scores.get(movie.id, 0.0))
        ranking = _normalize(ranking_scores.get(movie.id, 0.0))
        freshness = _normalize(freshness_scores.get(movie.id, 0.0))

        if has_interest_signal:
            base_score = (
                tag_affinity * active_weights["tag_affinity"]
                + context_affinity * active_weights["context_affinity"]
                + actor_affinity * active_weights["actor_affinity"]
                + heat * active_weights["heat"]
                + ranking * active_weights["ranking"]
                + similarity * active_weights.get("similarity", 0.0)
            )
        elif extreme_cold_start:
            base_score = freshness
        else:
            base_score = (
                heat * COLD_START_WEIGHTS["heat"]
                + ranking * COLD_START_WEIGHTS["ranking"]
                + freshness * COLD_START_WEIGHTS["freshness"]
            )

        multipliers = _movie_multipliers(
            movie.id,
            taste=taste,
            exposure_counts=exposure_counts,
            snapshot_date=snapshot_date,
        )
        score = base_score * multipliers[0] * multipliers[1] * multipliers[2]

        if pool_limit > 0:
            entry = (
                float(score),
                _release_sort_value(movie),
                movie.created_at or datetime.min,
                movie.id,
                movie,
                multipliers,
            )
            if len(heap) < pool_limit:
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

    pool: list[_ScoredRecommendation] = []
    for score, _release, _created, _movie_id, movie, multipliers in heap:
        watched_multiplier, rating_multiplier, fatigue_multiplier = multipliers

        signal_scores = {
            "tag_affinity": _normalize(tag_scores.get(movie.id, 0.0)),
            "context_affinity": _normalize(context_scores.get(movie.id, 0.0)),
            "actor_affinity": _normalize(actor_scores.get(movie.id, 0.0)),
            "similarity": _normalize(similarity_scores.get(movie.id, 0.0)),
            "heat": _normalize(heat_scores.get(movie.id, 0.0)),
            "ranking": _normalize(ranking_scores.get(movie.id, 0.0)),
            "freshness": _normalize(freshness_scores.get(movie.id, 0.0)),
            "watched_multiplier": watched_multiplier,
            "rating_multiplier": rating_multiplier,
            "fatigue_multiplier": fatigue_multiplier,
        }
        reason_codes: list[str] = []
        if movie.id in high_rated_matched_ids:
            reason_codes.append("high_rated_affinity")
        if signal_scores["tag_affinity"] > 0:
            reason_codes.append("tag_affinity")
        if signal_scores["context_affinity"] > 0:
            reason_codes.append("context_affinity")
        if signal_scores["similarity"] > 0:
            reason_codes.append("similar_recent_play")
        if signal_scores["actor_affinity"] > 0:
            reason_codes.append("actor_affinity")
        if signal_scores["ranking"] > 0:
            reason_codes.append("ranking_trending")
        if signal_scores["heat"] > 0:
            reason_codes.append("popular_movie")
        if extreme_cold_start or (
            not has_interest_signal and signal_scores["freshness"] > 0
        ):
            reason_codes.append("new_release")
        pool.append(
            _ScoredRecommendation(movie, score, reason_codes, signal_scores)
        )

    pool.sort(
        key=lambda item: (
            item.score,
            _release_sort_value(item.movie),
            item.movie.created_at or datetime.min,
            item.movie.id,
        ),
        reverse=True,
    )
    ranked = _rerank_with_diversity(pool, limit=safe_limit)
    stats = {
        "cold_start": not has_interest_signal,
        "extreme_cold_start": extreme_cold_start,
        "recent_seed_movies": len(taste.recent_seed_ids),
        "candidate_movies": len(movies),
    }
    return ranked, stats


def _resolve_reason_texts(
    reason_codes: Sequence[str],
    stored_reason_texts: Sequence[str] | None = None,
    *,
    locale: str | None = None,
) -> list[str]:
    stored = list(stored_reason_texts or [])
    if not reason_codes:
        return stored
    resolved: list[str] = []
    for index, code in enumerate(reason_codes):
        fallback = stored[index] if index < len(stored) else None
        text = translate(
            f"discovery.daily.reason.{code}",
            locale=locale,
            default=fallback,
        )
        if text:
            resolved.append(text)
    return resolved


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
    ranked, score_stats = _score_movies(
        movies,
        snapshot_date=snapshot_date,
        progress_callback=progress_callback,
        limit=safe_limit,
    )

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
    purge_before = snapshot_date - timedelta(days=EXPOSURE_RETENTION_DAYS)

    with get_database().atomic():
        DailyRecommendationItem.delete().execute()
        DailyRecommendationExposure.delete().where(
            DailyRecommendationExposure.snapshot_date == snapshot_date
        ).execute()
        DailyRecommendationExposure.delete().where(
            DailyRecommendationExposure.snapshot_date < purge_before
        ).execute()

        item_rows = [
            {
                "snapshot_date": snapshot_date,
                "movie": item.movie.id,
                "rank": rank,
                "score": item.score,
                "reason_codes": item.reason_codes,
                "reason_texts": _resolve_reason_texts(
                    item.reason_codes,
                    locale=DEFAULT_LANGUAGE,
                ),
                "signal_scores": item.signal_scores,
                "generated_at": generated_at,
                "created_at": generated_at,
                "updated_at": generated_at,
            }
            for rank, item in enumerate(ranked, start=1)
        ]
        exposure_rows = [
            {
                "snapshot_date": snapshot_date,
                "movie": item.movie.id,
                "rank": rank,
                "score": item.score,
                "created_at": generated_at,
            }
            for rank, item in enumerate(ranked, start=1)
        ]
        if item_rows:
            DailyRecommendationItem.insert_many(item_rows).execute()
            DailyRecommendationExposure.insert_many(exposure_rows).execute()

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
        reason_codes = list(row.reason_codes or [])
        reason_texts = _resolve_reason_texts(reason_codes, row.reason_texts or [])
        items.append(
            DailyRecommendationMovieResource.model_validate(
                {
                    **base_resource.model_dump(),
                    "snapshot_date": row.snapshot_date,
                    "generated_at": row.generated_at,
                    "rank": row.rank,
                    "recommendation_score": row.score,
                    "reason_codes": reason_codes,
                    "reason_texts": reason_texts,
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
