"""片库漫游与角落发掘服务：基于纯 PostgreSQL 多维度采样并交错混排为单向探索流，支持可选视觉跨界。"""

from __future__ import annotations

import math
import random
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from loguru import logger
from peewee import JOIN, fn

from src.common.runtime_time import runtime_now
from src.config.optional_services import image_search_enabled
from src.model import (
    Actor,
    Media,
    Movie,
    MovieActor,
    MoviePlotImage,
    MovieTag,
    Tag,
    get_database,
)
from src.model.expressions import year_expression
from src.schema.discovery.roam import (
    RoamMovieItemResource,
    RoamRequest,
    RoamResponseResource,
    RoamScope,
)
from src.service.catalog.actor_service import FEMALE_GENDER
from src.service.catalog.movie_query_service import load_movie_cards_by_ids
from src.service.discovery._taste_signals import (
    TASTE_TAG_EXCLUDE_NAMES,
    TasteSignals,
    load_movie_diversity_actor_ids,
    load_taste_signals,
    rank_seed_tags,
    viewed_movie_exists_expression,
    watched_movie_exists_expression,
)
from src.service.discovery.qdrant_plot_image_store import get_qdrant_plot_image_store
from src.service.helpers import playable_exists_expression

SOURCE_TAG_NEW_FACES = "tag_new_faces"
SOURCE_SERIES_DEEP_DIVE = "series_deep_dive"
SOURCE_CREATOR_EXPLORE = "creator_explore"
SOURCE_ERA_GEMS = "era_gems"
SOURCE_DUSTY_LIBRARY = "dusty_library"
SOURCE_NICHE_ACTRESS = "niche_actress"
SOURCE_BLIND_BOX = "blind_box"
SOURCE_VISUAL_CROSSOVER = "visual_crossover"

ANCHORED_SOURCES = (
    SOURCE_TAG_NEW_FACES,
    SOURCE_ERA_GEMS,
    SOURCE_CREATOR_EXPLORE,
    SOURCE_SERIES_DEEP_DIVE,
)

GLOBAL_MAX_PER_ACTRESS = 2
MAX_CANDIDATE_POOL_MULTIPLIER = 15
MIN_CANDIDATE_POOL_SIZE = 160
BLIND_BOX_SMALL_RANGE_THRESHOLD = 500
BLIND_BOX_PROBE_COUNT = 6
DUSTY_LIBRARY_MIN_ITEMS_FOR_ALL_SCOPE = 3
NICHE_ACTRESS_MIN_MOVIES = 3
NICHE_ACTRESS_MAX_MOVIES = 20
NICHE_ACTRESS_CACHE_LIMIT = 200
COLD_START_MIN_SERIES_MOVIES = 4
COLD_START_MIN_CREATOR_MOVIES = 4
ERA_GEMS_MIN_YEAR_MOVIES = 4
ERA_GEMS_MIN_POSITIVE_HEATS = 5
VISUAL_CROSSOVER_SEED_PLOT_LIMIT = 6

CATALOG_CACHE_TTL_SECONDS = 6 * 3600
_CACHE_LOCK = threading.Lock()
_ERA_HEAT_BAND_CACHE: dict[
    tuple[str, str, int], tuple[float, int, int | None]
] = {}
_AGGREGATE_CACHE: dict[tuple[str, str, str], tuple[float, tuple[int, int], Any]] = {}


@dataclass(frozen=True, slots=True)
class _RoamBucket:
    bucket_key: str
    source_type: str
    movie_ids: list[int]
    actors_by_movie_id: dict[int, list[int]]


@dataclass(slots=True)
class _RoamContext:
    scope: RoamScope
    exclude_watched: bool
    prefer_new_faces: bool
    bucket_limit: int
    rng: random.Random
    taste: TasteSignals
    session_excluded_movie_ids: set[int]
    global_used_movie_ids: set[int]
    global_actress_counts: dict[int, int]
    used_bucket_keys: set[str]

    @property
    def excluded_movie_ids(self) -> set[int]:
        if not self.global_used_movie_ids:
            return self.session_excluded_movie_ids
        return self.session_excluded_movie_ids | self.global_used_movie_ids

    @property
    def soft_avoid_actresses(self) -> set[int] | None:
        if not self.prefer_new_faces or not self.taste.known_actress_ids:
            return None
        return self.taste.known_actress_ids


def clear_era_heat_band_cache() -> None:
    """清空漫游聚合与年代分位内存缓存，便于测试隔离或手动刷新。"""
    with _CACHE_LOCK:
        _ERA_HEAT_BAND_CACHE.clear()
        _AGGREGATE_CACHE.clear()


def _db_cache_name() -> str:
    return str(getattr(get_database(), "database", "") or "")


def _catalog_signature() -> tuple[int, int]:
    row = Movie.select(fn.COUNT(Movie.id), fn.COALESCE(fn.MAX(Movie.id), 0)).tuples().first()
    if not row:
        return (0, 0)
    return (int(row[0] or 0), int(row[1] or 0))


def _cached_aggregate(kind: str, scope: RoamScope, loader: Callable[[], Any]) -> Any:
    key = (_db_cache_name(), scope, kind)
    sig = _catalog_signature()
    now = time.monotonic()
    with _CACHE_LOCK:
        cached = _AGGREGATE_CACHE.get(key)
        if cached is not None and cached[1] == sig and now - cached[0] < CATALOG_CACHE_TTL_SECONDS:
            return cached[2]
    value = loader()
    with _CACHE_LOCK:
        _AGGREGATE_CACHE[key] = (now, sig, value)
    return value


def _resolve_seed(seed: int | None) -> int:
    return int(seed) if seed is not None else random.SystemRandom().randint(1, 2**31 - 1)


def _scope_movie_conditions(
    scope: RoamScope,
    *,
    exclude_watched: bool = False,
) -> list[Any]:
    conditions: list[Any] = [
        Movie.is_collection == False,
        Movie.is_blacklisted == False,
    ]
    if scope == "playable":
        conditions.append(playable_exists_expression())
    if exclude_watched:
        conditions.append(~watched_movie_exists_expression())
    return conditions


def _apply_sql_exclusions(query, excluded_ids: set[int]):
    return query.where(Movie.id.not_in(list(excluded_ids))) if excluded_ids else query


def _pool_limit(bucket_limit: int) -> int:
    return max(bucket_limit * MAX_CANDIDATE_POOL_MULTIPLIER, MIN_CANDIDATE_POOL_SIZE)


def _rank_by_heat(
    candidates: Sequence[tuple[int, int]],
    rng: random.Random,
) -> list[int]:
    """有热度数据时按 log 热度加权随机排序（高热优先且保留换批随机性）；全无热度时退化为纯随机。"""
    if not candidates:
        return []
    if not any(heat > 0 for _, heat in candidates):
        ids = [movie_id for movie_id, _ in candidates]
        rng.shuffle(ids)
        return ids
    scored = [
        ((1.0 + math.log1p(max(heat, 0))) * (0.4 + rng.random()), movie_id)
        for movie_id, heat in candidates
    ]
    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [movie_id for _, movie_id in scored]


def _fetch_bounded_movie_ids(
    base_query,
    *,
    rng: random.Random,
    pool_limit: int,
    excluded_ids: set[int],
) -> list[int]:
    """融合高热前缀与随机主键锚点采样，并在池内按热度加权排序；全无热度时退化为纯随机锚点采样。"""
    filtered = _apply_sql_exclusions(base_query.clone(), excluded_ids)
    candidates: list[tuple[int, int]] = []
    seen: set[int] = set()

    def _collect(rows) -> None:
        for movie_id, heat in rows:
            if len(candidates) >= pool_limit:
                break
            mid = int(movie_id)
            if mid not in excluded_ids and mid not in seen:
                seen.add(mid)
                candidates.append((mid, int(heat or 0)))

    hot_limit = pool_limit // 2
    if hot_limit > 0:
        hot_rows = (
            filtered.select(Movie.id, Movie.heat)
            .where(Movie.heat > 0)
            .order_by(Movie.heat.desc(), Movie.id.desc())
            .limit(hot_limit)
            .tuples()
        )
        _collect(hot_rows)

    remaining = pool_limit - len(candidates)
    if remaining > 0:
        bounds = filtered.select(fn.MIN(Movie.id), fn.MAX(Movie.id)).tuples().first()
        if bounds and bounds[0] is not None and bounds[1] is not None:
            min_id, max_id = int(bounds[0]), int(bounds[1])
            pivot = rng.randint(min_id, max_id)
            first_rows = (
                filtered.select(Movie.id, Movie.heat)
                .where(Movie.id >= pivot)
                .order_by(Movie.id.asc())
                .limit(remaining + len(seen))
                .tuples()
            )
            _collect(first_rows)
            wrap_remaining = pool_limit - len(candidates)
            if wrap_remaining > 0 and pivot > min_id:
                wrap_rows = (
                    filtered.select(Movie.id, Movie.heat)
                    .where(Movie.id < pivot)
                    .order_by(Movie.id.asc())
                    .limit(wrap_remaining + len(seen))
                    .tuples()
                )
                _collect(wrap_rows)

    return _rank_by_heat(candidates, rng)


def _select_diverse_movies(
    candidate_movie_ids: Sequence[int],
    *,
    limit: int,
    excluded_movie_ids: set[int],
    global_actress_counts: dict[int, int],
    max_global_per_actress: int = GLOBAL_MAX_PER_ACTRESS,
    hard_excluded_actress_ids: set[int] | None = None,
    soft_avoid_actress_ids: set[int] | None = None,
) -> tuple[list[int], dict[int, list[int]]]:
    """从有序候选中挑选满足单桶女优唯一与全局上限的影片 ID。"""
    if limit <= 0:
        return [], {}

    filtered_ids: list[int] = []
    seen: set[int] = set()
    for raw_id in candidate_movie_ids:
        movie_id = int(raw_id)
        if movie_id in excluded_movie_ids or movie_id in seen:
            continue
        seen.add(movie_id)
        filtered_ids.append(movie_id)
    if not filtered_ids:
        return [], {}

    actors_by_movie_id = load_movie_diversity_actor_ids(filtered_ids)

    def _pick(avoid_actresses: set[int] | None) -> list[int]:
        selected: list[int] = []
        bucket_used_actresses: set[int] = set()
        for movie_id in filtered_ids:
            if len(selected) >= limit:
                break
            actor_ids = actors_by_movie_id.get(movie_id, [])
            if hard_excluded_actress_ids and any(
                actor_id in hard_excluded_actress_ids for actor_id in actor_ids
            ):
                continue
            if avoid_actresses and any(
                actor_id in avoid_actresses for actor_id in actor_ids
            ):
                continue
            if any(actor_id in bucket_used_actresses for actor_id in actor_ids):
                continue
            if any(
                global_actress_counts.get(actor_id, 0) >= max_global_per_actress
                for actor_id in actor_ids
            ):
                continue
            selected.append(movie_id)
            bucket_used_actresses.update(actor_ids)
        return selected

    selected = _pick(soft_avoid_actress_ids)
    # 仅在严格新面孔筛选结果为空时温和回退，避免已知演员渗入已有新面孔的批次。
    if not selected and soft_avoid_actress_ids:
        selected = _pick(None)
    return selected, actors_by_movie_id


def _sample_diverse_from_query(
    ctx: _RoamContext,
    base_query,
    *,
    limit: int | None = None,
) -> tuple[list[int], dict[int, list[int]]]:
    target = limit or ctx.bucket_limit
    candidate_ids = _fetch_bounded_movie_ids(
        base_query,
        rng=ctx.rng,
        pool_limit=_pool_limit(target),
        excluded_ids=ctx.excluded_movie_ids,
    )
    return _select_diverse_movies(
        candidate_ids,
        limit=target,
        excluded_movie_ids=ctx.excluded_movie_ids,
        global_actress_counts=ctx.global_actress_counts,
        soft_avoid_actress_ids=ctx.soft_avoid_actresses,
    )


def _shuffle_weighted_anchors(
    anchors: Sequence[tuple[Any, float]],
    rng: random.Random,
) -> list[Any]:
    """按权重做温和扰动排序：偏好权重高的锚点更易被选中，同时保持刷新多样性。"""
    if not anchors:
        return []
    scored = [
        (max(weight, 0.01) * (0.4 + rng.random()), item)
        for item, weight in anchors
    ]
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [item for _, item in scored]


def _tag_anchors(ctx: _RoamContext) -> Iterator[int]:
    seen_ids: set[int] = set()
    if ctx.taste.compressed_seed_weights:
        ranked_tags, _ = rank_seed_tags(ctx.taste.compressed_seed_weights, limit=20)
        weighted = [(tag_id, weight) for tag_id, _, _, weight in ranked_tags]
        for tag_id in _shuffle_weighted_anchors(weighted, ctx.rng):
            if tag_id not in seen_ids:
                seen_ids.add(tag_id)
                yield tag_id

    popular = _cached_aggregate(
        "popular_tags",
        ctx.scope,
        lambda: [
            (int(tag_id), float(count))
            for tag_id, count in (
                MovieTag.select(Tag.id, fn.COUNT(MovieTag.movie))
                .join(Tag, JOIN.INNER, on=(MovieTag.tag == Tag.id))
                .switch(MovieTag)
                .join(Movie, JOIN.INNER, on=(MovieTag.movie == Movie.id))
                .where(
                    Tag.name.not_in(list(TASTE_TAG_EXCLUDE_NAMES)),
                    *_scope_movie_conditions(ctx.scope),
                )
                .group_by(Tag.id)
                .order_by(fn.COUNT(MovieTag.movie).desc(), Tag.id.asc())
                .limit(30)
                .tuples()
            )
        ],
    )
    fallback_candidates = [item for item in popular if item[0] not in seen_ids]
    for tag_id in _shuffle_weighted_anchors(fallback_candidates, ctx.rng):
        seen_ids.add(tag_id)
        yield tag_id


def _build_tag_new_faces_bucket(ctx: _RoamContext) -> _RoamBucket | None:
    for tag_id in _tag_anchors(ctx):
        bucket_key = f"{SOURCE_TAG_NEW_FACES}:{tag_id}"
        if bucket_key in ctx.used_bucket_keys:
            continue
        base_query = (
            Movie.select(Movie.id)
            .join(MovieTag, JOIN.INNER, on=(MovieTag.movie == Movie.id))
            .where(
                MovieTag.tag == tag_id,
                *_scope_movie_conditions(ctx.scope, exclude_watched=ctx.exclude_watched),
            )
        )
        selected_ids, actors_by_movie_id = _sample_diverse_from_query(ctx, base_query)
        if not selected_ids:
            continue
        return _RoamBucket(
            bucket_key=bucket_key,
            source_type=SOURCE_TAG_NEW_FACES,
            movie_ids=selected_ids,
            actors_by_movie_id=actors_by_movie_id,
        )
    return None


def _series_anchors(ctx: _RoamContext) -> Iterator[int]:
    seen_ids: set[int] = set()
    if ctx.taste.compressed_seed_weights:
        series_weights: dict[int, float] = defaultdict(float)
        rows = (
            Movie.select(Movie.id, Movie.series)
            .where(
                Movie.id.in_(list(ctx.taste.compressed_seed_weights)),
                Movie.series.is_null(False),
            )
            .tuples()
        )
        for movie_id, series_id in rows:
            sid = int(series_id)
            series_weights[sid] += ctx.taste.compressed_seed_weights.get(int(movie_id), 0.0)
        top_series = sorted(series_weights.items(), key=lambda item: (-item[1], item[0]))[:20]
        for sid in _shuffle_weighted_anchors(top_series, ctx.rng):
            if sid not in seen_ids:
                seen_ids.add(sid)
                yield sid

    catalog_series = _cached_aggregate(
        "popular_series",
        ctx.scope,
        lambda: [
            (int(series_id), float(count))
            for series_id, count in (
                Movie.select(Movie.series, fn.COUNT(Movie.id))
                .where(
                    Movie.series.is_null(False),
                    *_scope_movie_conditions(ctx.scope),
                )
                .group_by(Movie.series)
                .having(fn.COUNT(Movie.id) >= COLD_START_MIN_SERIES_MOVIES)
                .order_by(fn.COUNT(Movie.id).desc(), Movie.series.asc())
                .limit(40)
                .tuples()
            )
        ],
    )
    fallback_candidates = [item for item in catalog_series if item[0] not in seen_ids]
    for series_id in _shuffle_weighted_anchors(fallback_candidates, ctx.rng):
        seen_ids.add(series_id)
        yield series_id


def _build_series_deep_dive_bucket(ctx: _RoamContext) -> _RoamBucket | None:
    for series_id in _series_anchors(ctx):
        bucket_key = f"{SOURCE_SERIES_DEEP_DIVE}:{series_id}"
        if bucket_key in ctx.used_bucket_keys:
            continue
        base_query = Movie.select(Movie.id).where(
            Movie.series == series_id,
            *_scope_movie_conditions(ctx.scope, exclude_watched=ctx.exclude_watched),
        )
        selected_ids, actors_by_movie_id = _sample_diverse_from_query(ctx, base_query)
        if not selected_ids:
            continue
        return _RoamBucket(
            bucket_key=bucket_key,
            source_type=SOURCE_SERIES_DEEP_DIVE,
            movie_ids=selected_ids,
            actors_by_movie_id=actors_by_movie_id,
        )
    return None


def _load_catalog_creators(scope: RoamScope) -> list[tuple[tuple[str, str], float]]:
    def _query(min_count: int) -> list[tuple[tuple[str, str], float]]:
        collected: list[tuple[tuple[str, str], float]] = []
        for kind, field in (("director", Movie.director_name), ("maker", Movie.maker_name)):
            rows = (
                Movie.select(field, fn.COUNT(Movie.id))
                .where(field.is_null(False), field != "", *_scope_movie_conditions(scope))
                .group_by(field)
                .having(fn.COUNT(Movie.id) >= min_count)
                .order_by(fn.COUNT(Movie.id).desc(), field.asc())
                .limit(25)
                .tuples()
            )
            for raw_name, count in rows:
                name = (raw_name or "").strip()
                if name:
                    collected.append(((kind, name), float(count)))
        return collected

    return _query(COLD_START_MIN_CREATOR_MOVIES) or _query(2)


def _creator_anchors(ctx: _RoamContext) -> Iterator[tuple[str, str]]:
    seen_keys: set[tuple[str, str]] = set()
    if ctx.taste.compressed_seed_weights:
        creator_weights: dict[tuple[str, str], float] = defaultdict(float)
        rows = (
            Movie.select(Movie.id, Movie.director_name, Movie.maker_name)
            .where(Movie.id.in_(list(ctx.taste.compressed_seed_weights)))
            .tuples()
        )
        for movie_id, director_name, maker_name in rows:
            weight = ctx.taste.compressed_seed_weights.get(int(movie_id), 0.0)
            director = (director_name or "").strip()
            maker = (maker_name or "").strip()
            if director:
                creator_weights[("director", director)] += weight
            if maker:
                creator_weights[("maker", maker)] += weight * 0.7
        top_creators = sorted(creator_weights.items(), key=lambda item: (-item[1], item[0]))[:24]
        for key in _shuffle_weighted_anchors(top_creators, ctx.rng):
            if key not in seen_keys:
                seen_keys.add(key)
                yield key

    catalog_creators = _cached_aggregate(
        "popular_creators",
        ctx.scope,
        lambda: _load_catalog_creators(ctx.scope),
    )
    fallback = [item for item in catalog_creators if item[0] not in seen_keys]
    for key in _shuffle_weighted_anchors(fallback, ctx.rng):
        seen_keys.add(key)
        yield key


def _build_creator_explore_bucket(ctx: _RoamContext) -> _RoamBucket | None:
    for kind, name in _creator_anchors(ctx):
        bucket_key = f"{SOURCE_CREATOR_EXPLORE}:{kind}:{name}"
        if bucket_key in ctx.used_bucket_keys:
            continue
        field = Movie.director_name if kind == "director" else Movie.maker_name
        base_query = Movie.select(Movie.id).where(
            field == name,
            *_scope_movie_conditions(ctx.scope, exclude_watched=ctx.exclude_watched),
        )
        selected_ids, actors_by_movie_id = _sample_diverse_from_query(ctx, base_query)
        if not selected_ids:
            continue
        return _RoamBucket(
            bucket_key=bucket_key,
            source_type=SOURCE_CREATOR_EXPLORE,
            movie_ids=selected_ids,
            actors_by_movie_id=actors_by_movie_id,
        )
    return None


def _year_counts(scope: RoamScope) -> dict[int, int]:
    def _load() -> dict[int, int]:
        year_expr = year_expression(Movie.release_date)
        rows = (
            Movie.select(year_expr.alias("release_year"), fn.COUNT(Movie.id))
            .where(Movie.release_date.is_null(False), *_scope_movie_conditions(scope))
            .group_by(year_expr)
            .tuples()
        )
        counts: dict[int, int] = {}
        for raw_year, count in rows:
            if raw_year is None:
                continue
            try:
                year = int(raw_year)
            except (TypeError, ValueError):
                continue
            # 限制 <= 9998，避免 datetime(year + 1, 1, 1) 触发 year 10000 越界。
            if 1900 < year <= 9998:
                counts[year] = int(count)
        return counts

    return _cached_aggregate("year_counts", scope, _load)


def _get_year_heat_floor(
    scope: RoamScope,
    year: int,
    year_movie_count: int,
) -> int | None:
    """获取某年份的 P60 热度下限（过滤垫底冷门、保留头部高热；6 小时内存 TTL 缓存）。"""
    cache_key = (_db_cache_name(), scope, year)
    now = time.monotonic()
    with _CACHE_LOCK:
        cached = _ERA_HEAT_BAND_CACHE.get(cache_key)
        if (
            cached is not None
            and cached[1] == year_movie_count
            and now - cached[0] < CATALOG_CACHE_TTL_SECONDS
        ):
            return cached[2]

    rows = (
        Movie.select(Movie.heat)
        .where(
            Movie.release_date >= datetime(year, 1, 1),
            Movie.release_date < datetime(year + 1, 1, 1),
            Movie.heat > 0,
            *_scope_movie_conditions(scope),
        )
        .tuples()
    )
    positive_heats = sorted(int(heat) for (heat,) in rows if heat and int(heat) > 0)
    if len(positive_heats) < ERA_GEMS_MIN_POSITIVE_HEATS:
        floor: int | None = None
    else:
        p60_index = int((len(positive_heats) - 1) * 0.60)
        floor = positive_heats[p60_index]

    with _CACHE_LOCK:
        _ERA_HEAT_BAND_CACHE[cache_key] = (now, year_movie_count, floor)
    return floor


def _build_era_gems_bucket(ctx: _RoamContext) -> _RoamBucket | None:
    counts_by_year = _year_counts(ctx.scope)
    if not counts_by_year:
        return None

    current_year = runtime_now().year
    eligible_years = [
        year for year, count in counts_by_year.items() if count >= ERA_GEMS_MIN_YEAR_MOVIES
    ] or list(counts_by_year.keys())
    historical = sorted(year for year in eligible_years if year < current_year)
    recent = sorted(year for year in eligible_years if year >= current_year)
    ctx.rng.shuffle(historical)
    ctx.rng.shuffle(recent)

    for year in historical + recent:
        bucket_key = f"{SOURCE_ERA_GEMS}:{year}"
        if bucket_key in ctx.used_bucket_keys:
            continue
        year_base = Movie.select(Movie.id).where(
            Movie.release_date >= datetime(year, 1, 1),
            Movie.release_date < datetime(year + 1, 1, 1),
            *_scope_movie_conditions(ctx.scope, exclude_watched=ctx.exclude_watched),
        )
        heat_floor = _get_year_heat_floor(ctx.scope, year, counts_by_year[year])
        selected_ids: list[int] = []
        actors_by_movie_id: dict[int, list[int]] = {}
        if heat_floor is not None:
            selected_ids, actors_by_movie_id = _sample_diverse_from_query(
                ctx,
                year_base.clone().where(Movie.heat >= heat_floor),
            )
        if not selected_ids:
            selected_ids, actors_by_movie_id = _sample_diverse_from_query(ctx, year_base)
        if not selected_ids:
            continue
        return _RoamBucket(
            bucket_key=bucket_key,
            source_type=SOURCE_ERA_GEMS,
            movie_ids=selected_ids,
            actors_by_movie_id=actors_by_movie_id,
        )
    return None


def _build_dusty_library_bucket(
    ctx: _RoamContext,
    *,
    min_items: int = 1,
) -> _RoamBucket | None:
    if SOURCE_DUSTY_LIBRARY in ctx.used_bucket_keys or not ctx.exclude_watched:
        return None
    pool_limit = max(ctx.bucket_limit * 16, 160)
    query = _apply_sql_exclusions(
        Movie.select(
            Movie.id,
            Movie.heat,
            fn.MIN(Media.created_at).alias("oldest_media_at"),
        )
        .join(Media, JOIN.INNER, on=(Media.movie == Movie.movie_number))
        .where(
            Movie.is_collection == False,
            Movie.is_blacklisted == False,
            Media.valid == True,
            ~watched_movie_exists_expression(),
            ~viewed_movie_exists_expression(),
        ),
        ctx.excluded_movie_ids,
    )
    rows = list(
        query.group_by(Movie.id, Movie.heat)
        .order_by(fn.MIN(Media.created_at).asc(), Movie.heat.desc(), Movie.id.asc())
        .limit(pool_limit)
        .tuples()
    )
    ordered_rows = [
        (int(movie_id), int(heat or 0))
        for movie_id, heat, _oldest_at in rows
        if int(movie_id) not in ctx.excluded_movie_ids
    ]
    if not ordered_rows:
        return None

    # 有热度数据时综合「热度权重 + 吃灰时长」排序，无热度时退回「越早入库越优先 + 轻微扰动」。
    max_heat = max(heat for _, heat in ordered_rows)
    if max_heat > 0:
        max_log_heat = math.log1p(max_heat)
        total = len(ordered_rows)
        scored = [
            (
                0.55 * (math.log1p(max(heat, 0)) / max_log_heat)
                + 0.45 * (1.0 - index / total)
                + ctx.rng.uniform(0.0, 0.25),
                movie_id,
            )
            for index, (movie_id, heat) in enumerate(ordered_rows)
        ]
        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        candidate_ids = [movie_id for _, movie_id in scored]
    else:
        jitter_band = max(4, min(len(ordered_rows) // 3, ctx.bucket_limit))
        perturbed = [
            (index + ctx.rng.uniform(0.0, float(jitter_band)), movie_id)
            for index, (movie_id, _) in enumerate(ordered_rows)
        ]
        perturbed.sort(key=lambda item: item[0])
        candidate_ids = [movie_id for _, movie_id in perturbed]

    selected_ids, actors_by_movie_id = _select_diverse_movies(
        candidate_ids,
        limit=ctx.bucket_limit,
        excluded_movie_ids=ctx.excluded_movie_ids,
        global_actress_counts=ctx.global_actress_counts,
        soft_avoid_actress_ids=ctx.soft_avoid_actresses,
    )
    if len(selected_ids) < min_items:
        return None
    return _RoamBucket(
        bucket_key=SOURCE_DUSTY_LIBRARY,
        source_type=SOURCE_DUSTY_LIBRARY,
        movie_ids=selected_ids,
        actors_by_movie_id=actors_by_movie_id,
    )


def _niche_actress_pool(scope: RoamScope) -> list[tuple[int, float]]:
    """按当前作用域（all / playable）直接统计未订阅少产女优池与平均热度，避免跨作用域误算。"""
    return _cached_aggregate(
        "niche_actresses",
        scope,
        lambda: [
            (int(actor_id), float(avg_heat or 0.0))
            for actor_id, avg_heat in (
                MovieActor.select(Actor.id, fn.AVG(Movie.heat))
                .join(Actor, JOIN.INNER, on=(MovieActor.actor == Actor.id))
                .switch(MovieActor)
                .join(Movie, JOIN.INNER, on=(MovieActor.movie == Movie.id))
                .where(
                    Actor.gender == FEMALE_GENDER,
                    Actor.is_subscribed == False,
                    Actor.merged_into.is_null(),
                    *_scope_movie_conditions(scope),
                )
                .group_by(Actor.id)
                .having(
                    (fn.COUNT(Movie.id) >= NICHE_ACTRESS_MIN_MOVIES)
                    & (fn.COUNT(Movie.id) <= NICHE_ACTRESS_MAX_MOVIES)
                )
                .order_by(fn.AVG(Movie.heat).desc(), fn.MAX(Movie.heat).desc(), Actor.id.asc())
                .limit(NICHE_ACTRESS_CACHE_LIMIT)
                .tuples()
            )
        ],
    )


def _build_niche_actress_bucket(ctx: _RoamContext) -> _RoamBucket | None:
    if SOURCE_NICHE_ACTRESS in ctx.used_bucket_keys:
        return None

    all_niche_actors = list(_niche_actress_pool(ctx.scope))
    if not all_niche_actors:
        return None

    if ctx.soft_avoid_actresses:
        fresh_actors = [
            item for item in all_niche_actors if item[0] not in ctx.soft_avoid_actresses
        ]
        actor_pool = fresh_actors or all_niche_actors
    else:
        actor_pool = all_niche_actors

    weighted_actors = [
        (actor_id, 1.0 + math.log1p(max(avg_heat, 0.0)))
        for actor_id, avg_heat in actor_pool
    ]
    sampled_actor_ids = _shuffle_weighted_anchors(weighted_actors, ctx.rng)[
        : max(ctx.bucket_limit * 5, 40)
    ]

    movie_query = _apply_sql_exclusions(
        MovieActor.select(MovieActor.actor, Movie.id, Movie.heat)
        .join(Movie, JOIN.INNER, on=(MovieActor.movie == Movie.id))
        .where(
            MovieActor.actor.in_(sampled_actor_ids),
            *_scope_movie_conditions(ctx.scope, exclude_watched=ctx.exclude_watched),
        ),
        ctx.excluded_movie_ids,
    )
    movies_by_actor: dict[int, list[tuple[int, int]]] = defaultdict(list)
    for actor_id, movie_id, heat in movie_query.tuples():
        mid = int(movie_id)
        if mid not in ctx.excluded_movie_ids:
            movies_by_actor[int(actor_id)].append((mid, int(heat or 0)))

    picked_candidates: list[tuple[int, int]] = []
    for actor_id in sampled_actor_ids:
        actor_movies = movies_by_actor.get(actor_id)
        if not actor_movies:
            continue
        actor_movies.sort(key=lambda item: (-item[1], item[0]))
        top_slice = actor_movies[:3] if actor_movies[0][1] > 0 else actor_movies
        picked_candidates.append(ctx.rng.choice(top_slice))

    candidate_ids = _rank_by_heat(picked_candidates, ctx.rng)

    selected_ids, actors_by_movie_id = _select_diverse_movies(
        candidate_ids,
        limit=ctx.bucket_limit,
        excluded_movie_ids=ctx.excluded_movie_ids,
        global_actress_counts=ctx.global_actress_counts,
        soft_avoid_actress_ids=ctx.soft_avoid_actresses,
    )
    if not selected_ids:
        return None
    return _RoamBucket(
        bucket_key=SOURCE_NICHE_ACTRESS,
        source_type=SOURCE_NICHE_ACTRESS,
        movie_ids=selected_ids,
        actors_by_movie_id=actors_by_movie_id,
    )


def _build_blind_box_bucket(
    ctx: _RoamContext,
    *,
    limit: int | None = None,
) -> _RoamBucket | None:
    if SOURCE_BLIND_BOX in ctx.used_bucket_keys:
        return None

    target = limit or ctx.bucket_limit
    base_query = _apply_sql_exclusions(
        Movie.select(Movie.id, Movie.cover_image, Movie.heat).where(
            *_scope_movie_conditions(ctx.scope, exclude_watched=ctx.exclude_watched)
        ),
        ctx.excluded_movie_ids,
    )
    bounds = base_query.select(fn.MIN(Movie.id), fn.MAX(Movie.id)).tuples().first()
    if not bounds or bounds[0] is None or bounds[1] is None:
        return None
    min_id, max_id = int(bounds[0]), int(bounds[1])

    probed: dict[int, tuple[bool, int]] = {}

    def _probe(start_id: int, probe_limit: int) -> None:
        rows = (
            base_query.select(Movie.id, Movie.cover_image, Movie.heat)
            .where(Movie.id >= start_id)
            .order_by(Movie.id.asc())
            .limit(probe_limit)
            .tuples()
        )
        for movie_id, cover_image_id, heat in rows:
            mid = int(movie_id)
            if mid not in ctx.excluded_movie_ids and mid not in probed:
                probed[mid] = (cover_image_id is not None, int(heat or 0))

    if max_id - min_id <= BLIND_BOX_SMALL_RANGE_THRESHOLD:
        _probe(min_id, max(target * 15, 240))
    else:
        probe_window = max(target * 3, 40)
        for _ in range(BLIND_BOX_PROBE_COUNT):
            _probe(ctx.rng.randint(min_id, max_id), probe_window)
        if len(probed) < target * 2:
            _probe(min_id, probe_window * 2)

    if not probed:
        return None

    tiers: tuple[list[tuple[int, int]], list[tuple[int, int]], list[tuple[int, int]]] = (
        [],
        [],
        [],
    )
    for movie_id in sorted(probed):
        has_cover, heat = probed[movie_id]
        tier_index = 0 if (has_cover and heat > 0) else (1 if (has_cover or heat > 0) else 2)
        tiers[tier_index].append((movie_id, heat))
    candidate_ids = (
        _rank_by_heat(tiers[0], ctx.rng)
        + _rank_by_heat(tiers[1], ctx.rng)
        + _rank_by_heat(tiers[2], ctx.rng)
    )

    selected_ids, actors_by_movie_id = _select_diverse_movies(
        candidate_ids,
        limit=target,
        excluded_movie_ids=ctx.excluded_movie_ids,
        global_actress_counts=ctx.global_actress_counts,
        soft_avoid_actress_ids=ctx.soft_avoid_actresses,
    )
    if not selected_ids:
        return None
    return _RoamBucket(
        bucket_key=SOURCE_BLIND_BOX,
        source_type=SOURCE_BLIND_BOX,
        movie_ids=selected_ids,
        actors_by_movie_id=actors_by_movie_id,
    )


def _build_visual_crossover_bucket(ctx: _RoamContext) -> _RoamBucket | None:
    """可选视觉跨界采样：仅在图搜启用时查询已索引剧情图向量，未启用时绝不接触 Qdrant。"""
    if not image_search_enabled() or SOURCE_VISUAL_CROSSOVER in ctx.used_bucket_keys:
        return None

    seed_movie_ids = sorted(
        ctx.taste.moment_movie_ids | ctx.taste.high_rated_ids | ctx.taste.favorite_movie_ids
    )
    if not seed_movie_ids:
        return None

    plot_rows = list(
        MoviePlotImage.select(MoviePlotImage.id, MoviePlotImage.movie)
        .where(
            MoviePlotImage.movie.in_(seed_movie_ids),
            MoviePlotImage.image_search_index_status
            == MoviePlotImage.IMAGE_SEARCH_INDEX_STATUS_SUCCESS,
        )
        .order_by(MoviePlotImage.id.asc())
        .tuples()
    )
    if not plot_rows:
        return None

    plots_by_movie: dict[int, list[int]] = defaultdict(list)
    for plot_id, movie_id in plot_rows:
        plots_by_movie[int(movie_id)].append(int(plot_id))

    available_seed_movies = sorted(plots_by_movie.keys())
    ctx.rng.shuffle(available_seed_movies)
    selected_plot_ids: list[int] = []
    plot_to_seed_movie: dict[int, int] = {}
    for movie_id in available_seed_movies:
        if len(selected_plot_ids) >= VISUAL_CROSSOVER_SEED_PLOT_LIMIT:
            break
        plot_id = ctx.rng.choice(plots_by_movie[movie_id])
        selected_plot_ids.append(plot_id)
        plot_to_seed_movie[plot_id] = movie_id

    if not selected_plot_ids:
        return None

    hit_scores: dict[int, float] = {}
    matched_seed_movie_ids: set[int] = set()
    try:
        store = get_qdrant_plot_image_store()
        vectors_by_plot_id = store.retrieve_vectors(selected_plot_ids)
        if not vectors_by_plot_id:
            return None
        search_limit = max(ctx.bucket_limit * 3, 30)
        for plot_id in selected_plot_ids:
            vector = vectors_by_plot_id.get(plot_id)
            if vector is None:
                continue
            seed_movie_id = plot_to_seed_movie[plot_id]
            hits = store.search(
                vector,
                limit=search_limit,
                exclude_movie_ids=[seed_movie_id],
            )
            for hit in hits:
                target_id = int(hit.movie_id)
                if target_id == seed_movie_id or target_id in ctx.excluded_movie_ids:
                    continue
                matched_seed_movie_ids.add(seed_movie_id)
                if float(hit.score) > hit_scores.get(target_id, -1.0):
                    hit_scores[target_id] = float(hit.score)
    except Exception as exc:
        logger.warning("片库漫游跳过画面氛围跨界采样 detail={}", exc)
        return None

    if not hit_scores:
        return None

    eligible_heats = {
        int(movie_id): int(heat or 0)
        for movie_id, heat in Movie.select(Movie.id, Movie.heat)
        .where(
            Movie.id.in_(list(hit_scores)),
            *_scope_movie_conditions(ctx.scope, exclude_watched=ctx.exclude_watched),
        )
        .tuples()
    }
    if not eligible_heats:
        return None

    seed_actors = load_movie_diversity_actor_ids(sorted(matched_seed_movie_ids))
    hard_excluded_actresses = {
        actor_id for actor_ids in seed_actors.values() for actor_id in actor_ids
    }
    max_heat = max(eligible_heats.values())
    max_log_heat = math.log1p(max_heat) if max_heat > 0 else 0.0
    ranked_candidates = sorted(
        sorted(eligible_heats),
        key=lambda movie_id: (
            hit_scores[movie_id]
            + (
                0.12 * (math.log1p(max(eligible_heats[movie_id], 0)) / max_log_heat)
                if max_log_heat > 0
                else 0.0
            )
            + ctx.rng.uniform(0.0, 0.05),
            movie_id,
        ),
        reverse=True,
    )
    selected_ids, actors_by_movie_id = _select_diverse_movies(
        ranked_candidates,
        limit=ctx.bucket_limit,
        excluded_movie_ids=ctx.excluded_movie_ids,
        global_actress_counts=ctx.global_actress_counts,
        hard_excluded_actress_ids=hard_excluded_actresses,
        soft_avoid_actress_ids=ctx.soft_avoid_actresses,
    )
    if not selected_ids:
        return None
    return _RoamBucket(
        bucket_key=SOURCE_VISUAL_CROSSOVER,
        source_type=SOURCE_VISUAL_CROSSOVER,
        movie_ids=selected_ids,
        actors_by_movie_id=actors_by_movie_id,
    )


_SOURCE_BUILDERS: dict[str, Callable[[_RoamContext, int], _RoamBucket | None]] = {
    SOURCE_TAG_NEW_FACES: lambda ctx, _dmin: _build_tag_new_faces_bucket(ctx),
    SOURCE_SERIES_DEEP_DIVE: lambda ctx, _dmin: _build_series_deep_dive_bucket(ctx),
    SOURCE_CREATOR_EXPLORE: lambda ctx, _dmin: _build_creator_explore_bucket(ctx),
    SOURCE_ERA_GEMS: lambda ctx, _dmin: _build_era_gems_bucket(ctx),
    SOURCE_DUSTY_LIBRARY: lambda ctx, dmin: _build_dusty_library_bucket(ctx, min_items=dmin),
    SOURCE_NICHE_ACTRESS: lambda ctx, _dmin: _build_niche_actress_bucket(ctx),
    SOURCE_BLIND_BOX: lambda ctx, _dmin: _build_blind_box_bucket(ctx),
    SOURCE_VISUAL_CROSSOVER: lambda ctx, _dmin: _build_visual_crossover_bucket(ctx),
}


def _plan_source_order(scope: RoamScope, rng: random.Random) -> list[str]:
    """按作用域交错排布各采样维度，平衡偏好发掘与角落探索。"""
    anchored_group = [
        SOURCE_TAG_NEW_FACES,
        SOURCE_SERIES_DEEP_DIVE,
        SOURCE_CREATOR_EXPLORE,
    ]
    discovery_group = [
        SOURCE_ERA_GEMS,
        SOURCE_NICHE_ACTRESS,
        SOURCE_BLIND_BOX,
    ]
    rng.shuffle(anchored_group)
    rng.shuffle(discovery_group)

    order: list[str] = []
    if scope == "playable":
        order.append(SOURCE_DUSTY_LIBRARY)
    else:
        discovery_group.insert(1, SOURCE_DUSTY_LIBRARY)

    for index in range(max(len(anchored_group), len(discovery_group))):
        if index < len(anchored_group):
            order.append(anchored_group[index])
        if index < len(discovery_group):
            order.append(discovery_group[index])

    if image_search_enabled():
        order.insert(min(2, len(order)), SOURCE_VISUAL_CROSSOVER)
    return order


def _commit_bucket(ctx: _RoamContext, bucket: _RoamBucket) -> None:
    ctx.used_bucket_keys.add(bucket.bucket_key)
    ctx.global_used_movie_ids.update(bucket.movie_ids)
    for movie_id in bucket.movie_ids:
        for actor_id in bucket.actors_by_movie_id.get(movie_id, []):
            ctx.global_actress_counts[actor_id] += 1


def _collect_pass(
    ctx: _RoamContext,
    buckets: list[_RoamBucket],
    *,
    target_total: int,
    dusty_min_items: int,
) -> int:
    total = sum(len(bucket.movie_ids) for bucket in buckets)
    for source_type in _plan_source_order(ctx.scope, ctx.rng):
        if total >= target_total:
            return total
        bucket = _SOURCE_BUILDERS[source_type](ctx, dusty_min_items)
        if bucket is None or not bucket.movie_ids:
            continue
        _commit_bucket(ctx, bucket)
        buckets.append(bucket)
        total += len(bucket.movie_ids)

    if total < target_total:
        extra_sources = list(ANCHORED_SOURCES)
        ctx.rng.shuffle(extra_sources)
        while total < target_total:
            added_in_round = False
            for source_type in extra_sources:
                if total >= target_total:
                    break
                bucket = _SOURCE_BUILDERS[source_type](ctx, dusty_min_items)
                if bucket is None or not bucket.movie_ids:
                    continue
                _commit_bucket(ctx, bucket)
                buckets.append(bucket)
                total += len(bucket.movie_ids)
                added_in_round = True
            if not added_in_round:
                break

    if total < target_total:
        ctx.used_bucket_keys.discard(SOURCE_BLIND_BOX)
        fallback = _build_blind_box_bucket(ctx, limit=target_total - total)
        if fallback is not None and fallback.movie_ids:
            _commit_bucket(ctx, fallback)
            buckets.append(fallback)
            total += len(fallback.movie_ids)
    return total


def _interleave_buckets(
    buckets: Sequence[_RoamBucket],
    *,
    limit: int,
) -> list[tuple[int, str]]:
    """轮询交错各维度候选，让单向网格流里相邻卡片自然呈现不同来源惊喜。"""
    entries: list[tuple[int, str]] = []
    if not buckets or limit <= 0:
        return entries
    max_len = max(len(bucket.movie_ids) for bucket in buckets)
    for index in range(max_len):
        for bucket in buckets:
            if index < len(bucket.movie_ids):
                entries.append((bucket.movie_ids[index], bucket.source_type))
                if len(entries) >= limit:
                    return entries
    return entries


def build_roam(request: RoamRequest) -> RoamResponseResource:
    resolved_seed = _resolve_seed(request.seed)
    bucket_limit = max(4, min(8, (request.limit + 3) // 4))
    ctx = _RoamContext(
        scope=request.scope,
        exclude_watched=True,
        prefer_new_faces=True,
        bucket_limit=bucket_limit,
        rng=random.Random(resolved_seed),
        taste=load_taste_signals(),
        session_excluded_movie_ids={int(movie_id) for movie_id in request.exclude_movie_ids},
        global_used_movie_ids=set(),
        global_actress_counts=defaultdict(int),
        used_bucket_keys=set(),
    )

    dusty_min_items = (
        1
        if request.scope == "playable"
        else min(DUSTY_LIBRARY_MIN_ITEMS_FOR_ALL_SCOPE, bucket_limit)
    )
    buckets: list[_RoamBucket] = []
    collected = _collect_pass(
        ctx,
        buckets,
        target_total=request.limit,
        dusty_min_items=dusty_min_items,
    )

    # 未看且新面孔候选不足一整页时自动放宽到已看/常看演员，免去前端暴露算法开关。
    if collected < request.limit:
        ctx.exclude_watched = False
        ctx.prefer_new_faces = False
        ctx.used_bucket_keys.clear()
        _collect_pass(
            ctx,
            buckets,
            target_total=request.limit,
            dusty_min_items=1,
        )

    ordered_entries = _interleave_buckets(buckets, limit=request.limit)
    cards_by_id = load_movie_cards_by_ids(
        [movie_id for movie_id, _ in ordered_entries],
        exclude_blacklisted=True,
    )
    items = [
        RoamMovieItemResource(
            **cards_by_id[movie_id].model_dump(),
            source_type=source_type,
        )
        for movie_id, source_type in ordered_entries
        if movie_id in cards_by_id
    ]
    return RoamResponseResource(
        seed=resolved_seed,
        scope=request.scope,
        items=items,
        has_more=len(items) >= request.limit,
    )
