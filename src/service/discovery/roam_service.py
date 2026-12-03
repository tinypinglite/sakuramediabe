"""片库漫游与角落发掘服务：基于纯 PostgreSQL 元数据按多主题货架抽样，支持可选视觉跨界。"""

from __future__ import annotations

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

from src.common.errors import ApiError
from src.common.runtime_time import runtime_now
from src.config.optional_services import image_search_enabled
from src.i18n import translate
from src.model import (
    Actor,
    Media,
    Movie,
    MovieActor,
    MoviePlotImage,
    MovieSeries,
    MovieTag,
    Tag,
    get_database,
)
from src.model.expressions import year_expression
from src.schema.discovery.roam import (
    RoamRequest,
    RoamResponseResource,
    RoamScope,
    RoamShelfRefreshRequest,
    RoamShelfResource,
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

SHELF_TYPE_TAG_NEW_FACES = "tag_new_faces"
SHELF_TYPE_SERIES_DEEP_DIVE = "series_deep_dive"
SHELF_TYPE_CREATOR_EXPLORE = "creator_explore"
SHELF_TYPE_ERA_GEMS = "era_gems"
SHELF_TYPE_DUSTY_LIBRARY = "dusty_library"
SHELF_TYPE_NICHE_ACTRESS = "niche_actress"
SHELF_TYPE_BLIND_BOX = "blind_box"
SHELF_TYPE_VISUAL_CROSSOVER = "visual_crossover"

VALID_SHELF_TYPES = frozenset(
    {
        SHELF_TYPE_TAG_NEW_FACES,
        SHELF_TYPE_SERIES_DEEP_DIVE,
        SHELF_TYPE_CREATOR_EXPLORE,
        SHELF_TYPE_ERA_GEMS,
        SHELF_TYPE_DUSTY_LIBRARY,
        SHELF_TYPE_NICHE_ACTRESS,
        SHELF_TYPE_BLIND_BOX,
        SHELF_TYPE_VISUAL_CROSSOVER,
    }
)
ANCHORED_SHELF_TYPES = (
    SHELF_TYPE_TAG_NEW_FACES,
    SHELF_TYPE_ERA_GEMS,
    SHELF_TYPE_CREATOR_EXPLORE,
    SHELF_TYPE_SERIES_DEEP_DIVE,
)

GLOBAL_MAX_PER_ACTRESS = 2
MAX_CANDIDATE_POOL_MULTIPLIER = 15
MIN_CANDIDATE_POOL_SIZE = 240
BLIND_BOX_SMALL_RANGE_THRESHOLD = 500
BLIND_BOX_PROBE_COUNT = 6
DUSTY_LIBRARY_MIN_ITEMS_FOR_ALL_SCOPE = 4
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
    tuple[str, str, int], tuple[float, int, tuple[int, int] | None]
] = {}
_AGGREGATE_CACHE: dict[tuple[str, str, str], tuple[float, tuple[int, int], Any]] = {}

# (anchor_type, title_key, subtitle_key, preserve_key)
_EMPTY_SHELF_SPECS: dict[str, tuple[str | None, str, str, bool]] = {
    SHELF_TYPE_TAG_NEW_FACES: (
        "tag",
        "discovery.roam.shelf.tag_new_faces.empty_title",
        "discovery.roam.shelf.tag_new_faces.empty_subtitle",
        True,
    ),
    SHELF_TYPE_SERIES_DEEP_DIVE: (
        "series",
        "discovery.roam.shelf.series_deep_dive.empty_title",
        "discovery.roam.shelf.series_deep_dive.empty_subtitle",
        True,
    ),
    SHELF_TYPE_CREATOR_EXPLORE: (
        None,
        "discovery.roam.shelf.creator_explore.empty_title",
        "discovery.roam.shelf.creator_explore.empty_subtitle",
        True,
    ),
    SHELF_TYPE_ERA_GEMS: (
        "year",
        "discovery.roam.shelf.era_gems.empty_title",
        "discovery.roam.shelf.era_gems.empty_subtitle",
        True,
    ),
    SHELF_TYPE_DUSTY_LIBRARY: (
        "dusty",
        "discovery.roam.shelf.dusty_library.title",
        "discovery.roam.shelf.dusty_library.subtitle",
        False,
    ),
    SHELF_TYPE_NICHE_ACTRESS: (
        "niche_actress",
        "discovery.roam.shelf.niche_actress.title",
        "discovery.roam.shelf.niche_actress.subtitle",
        False,
    ),
    SHELF_TYPE_BLIND_BOX: (
        "blind_box",
        "discovery.roam.shelf.blind_box.title",
        "discovery.roam.shelf.blind_box.subtitle",
        False,
    ),
    SHELF_TYPE_VISUAL_CROSSOVER: (
        "visual",
        "discovery.roam.shelf.visual_crossover.title",
        "discovery.roam.shelf.visual_crossover.subtitle",
        False,
    ),
}


@dataclass(frozen=True, slots=True)
class _BuiltShelf:
    shelf_key: str
    shelf_type: str
    title: str
    subtitle: str
    anchor_type: str | None
    anchor_id: int | None
    anchor_label: str | None
    movie_ids: list[int]
    actors_by_movie_id: dict[int, list[int]]


@dataclass(slots=True)
class _RoamContext:
    scope: RoamScope
    exclude_watched: bool
    prefer_new_faces: bool
    items_per_shelf: int
    rng: random.Random
    taste: TasteSignals
    session_excluded_movie_ids: set[int]
    global_used_movie_ids: set[int]
    global_actress_counts: dict[int, int] | None
    excluded_shelf_keys: set[str]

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


def _pool_limit(items_per_shelf: int) -> int:
    return max(items_per_shelf * MAX_CANDIDATE_POOL_MULTIPLIER, MIN_CANDIDATE_POOL_SIZE)


def _fetch_bounded_movie_ids(
    base_query,
    *,
    rng: random.Random,
    pool_limit: int,
    excluded_ids: set[int],
) -> list[int]:
    """用随机主键锚点做有界范围采样，避免 30 万级全表 ORDER BY RANDOM()。"""
    filtered = _apply_sql_exclusions(base_query.clone(), excluded_ids)
    bounds = filtered.select(fn.MIN(Movie.id), fn.MAX(Movie.id)).tuples().first()
    if not bounds or bounds[0] is None or bounds[1] is None:
        return []
    min_id, max_id = int(bounds[0]), int(bounds[1])
    pivot = rng.randint(min_id, max_id)

    first_rows = (
        filtered.select(Movie.id)
        .where(Movie.id >= pivot)
        .order_by(Movie.id.asc())
        .limit(pool_limit)
        .tuples()
    )
    movie_ids = [
        int(movie_id)
        for (movie_id,) in first_rows
        if int(movie_id) not in excluded_ids
    ]
    remaining = pool_limit - len(movie_ids)
    if remaining > 0 and pivot > min_id:
        wrap_rows = (
            filtered.select(Movie.id)
            .where(Movie.id < pivot)
            .order_by(Movie.id.asc())
            .limit(remaining)
            .tuples()
        )
        seen = set(movie_ids)
        for (movie_id,) in wrap_rows:
            mid = int(movie_id)
            if mid not in excluded_ids and mid not in seen:
                seen.add(mid)
                movie_ids.append(mid)

    rng.shuffle(movie_ids)
    return movie_ids


def _select_diverse_movies(
    candidate_movie_ids: Sequence[int],
    *,
    limit: int,
    excluded_movie_ids: set[int],
    global_actress_counts: dict[int, int] | None = None,
    max_global_per_actress: int = GLOBAL_MAX_PER_ACTRESS,
    hard_excluded_actress_ids: set[int] | None = None,
    soft_avoid_actress_ids: set[int] | None = None,
) -> tuple[list[int], dict[int, list[int]]]:
    """从有序候选中挑选满足单货架女优唯一与全局上限的影片 ID。"""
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
        shelf_used_actresses: set[int] = set()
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
            if any(actor_id in shelf_used_actresses for actor_id in actor_ids):
                continue
            if global_actress_counts is not None and any(
                global_actress_counts.get(actor_id, 0) >= max_global_per_actress
                for actor_id in actor_ids
            ):
                continue
            selected.append(movie_id)
            shelf_used_actresses.update(actor_ids)
        return selected

    selected = _pick(soft_avoid_actress_ids)
    # 仅在严格新面孔筛选结果为空时温和回退，避免已知演员渗入已有新面孔的货架。
    if not selected and soft_avoid_actress_ids:
        selected = _pick(None)
    return selected, actors_by_movie_id


def _sample_diverse_from_query(
    ctx: _RoamContext,
    base_query,
) -> tuple[list[int], dict[int, list[int]]]:
    candidate_ids = _fetch_bounded_movie_ids(
        base_query,
        rng=ctx.rng,
        pool_limit=_pool_limit(ctx.items_per_shelf),
        excluded_ids=ctx.excluded_movie_ids,
    )
    return _select_diverse_movies(
        candidate_ids,
        limit=ctx.items_per_shelf,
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


def _iter_anchors(
    ctx: _RoamContext,
    preferred: Any | None,
    stream: Iterator[Any],
    key_fn: Callable[[Any], str],
) -> Iterator[Any]:
    preferred_key = key_fn(preferred) if preferred is not None else None
    if preferred is not None:
        yield preferred
    for anchor in stream:
        anchor_key = key_fn(anchor)
        if anchor_key == preferred_key or anchor_key in ctx.excluded_shelf_keys:
            continue
        yield anchor


def _parse_int_anchor(shelf_key: str | None, prefix: str) -> int | None:
    if not shelf_key or not shelf_key.startswith(f"{prefix}:"):
        return None
    try:
        return int(shelf_key[len(prefix) + 1 :])
    except ValueError:
        return None


def _tag_anchors(ctx: _RoamContext) -> Iterator[tuple[int, str]]:
    seen_ids: set[int] = set()
    if ctx.taste.compressed_seed_weights:
        ranked_tags, _ = rank_seed_tags(ctx.taste.compressed_seed_weights, limit=20)
        weighted = [((tag_id, tag_name), weight) for tag_id, tag_name, _, weight in ranked_tags]
        for tag_id, tag_name in _shuffle_weighted_anchors(weighted, ctx.rng):
            if tag_id not in seen_ids:
                seen_ids.add(tag_id)
                yield (tag_id, tag_name)

    popular = _cached_aggregate(
        "popular_tags",
        ctx.scope,
        lambda: [
            ((int(tag_id), str(tag_name)), float(count))
            for tag_id, tag_name, count in (
                MovieTag.select(Tag.id, Tag.name, fn.COUNT(MovieTag.movie))
                .join(Tag, JOIN.INNER, on=(MovieTag.tag == Tag.id))
                .switch(MovieTag)
                .join(Movie, JOIN.INNER, on=(MovieTag.movie == Movie.id))
                .where(
                    Tag.name.not_in(list(TASTE_TAG_EXCLUDE_NAMES)),
                    *_scope_movie_conditions(ctx.scope),
                )
                .group_by(Tag.id, Tag.name)
                .order_by(fn.COUNT(MovieTag.movie).desc(), Tag.id.asc())
                .limit(30)
                .tuples()
            )
        ],
    )
    fallback_candidates = [item for item in popular if item[0][0] not in seen_ids]
    for tag_id, tag_name in _shuffle_weighted_anchors(fallback_candidates, ctx.rng):
        seen_ids.add(tag_id)
        yield (tag_id, tag_name)


def _build_tag_new_faces_shelf(
    ctx: _RoamContext,
    *,
    preferred_shelf_key: str | None = None,
) -> _BuiltShelf | None:
    preferred_tag_id = _parse_int_anchor(preferred_shelf_key, SHELF_TYPE_TAG_NEW_FACES)
    preferred: tuple[int, str] | None = None
    if preferred_tag_id is not None:
        tag = Tag.get_or_none(Tag.id == preferred_tag_id)
        if tag is not None and tag.name not in TASTE_TAG_EXCLUDE_NAMES:
            preferred = (int(tag.id), str(tag.name))

    for tag_id, tag_name in _iter_anchors(
        ctx,
        preferred,
        _tag_anchors(ctx),
        lambda item: f"{SHELF_TYPE_TAG_NEW_FACES}:{item[0]}",
    ):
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
        return _BuiltShelf(
            shelf_key=f"{SHELF_TYPE_TAG_NEW_FACES}:{tag_id}",
            shelf_type=SHELF_TYPE_TAG_NEW_FACES,
            title=translate("discovery.roam.shelf.tag_new_faces.title", tag=tag_name),
            subtitle=translate("discovery.roam.shelf.tag_new_faces.subtitle", tag=tag_name),
            anchor_type="tag",
            anchor_id=tag_id,
            anchor_label=tag_name,
            movie_ids=selected_ids,
            actors_by_movie_id=actors_by_movie_id,
        )
    return None


def _series_anchors(ctx: _RoamContext) -> Iterator[tuple[int, str]]:
    seen_ids: set[int] = set()
    if ctx.taste.compressed_seed_weights:
        series_weights: dict[int, float] = defaultdict(float)
        series_names: dict[int, str] = {}
        rows = (
            Movie.select(Movie.id, MovieSeries.id, MovieSeries.name)
            .join(MovieSeries, JOIN.INNER, on=(Movie.series == MovieSeries.id))
            .where(Movie.id.in_(list(ctx.taste.compressed_seed_weights)))
            .tuples()
        )
        for movie_id, series_id, series_name in rows:
            sid = int(series_id)
            series_weights[sid] += ctx.taste.compressed_seed_weights.get(int(movie_id), 0.0)
            series_names[sid] = str(series_name)
        top_series = sorted(series_weights.items(), key=lambda item: (-item[1], item[0]))[:20]
        for sid in _shuffle_weighted_anchors(top_series, ctx.rng):
            if sid not in seen_ids:
                seen_ids.add(sid)
                yield (sid, series_names[sid])

    catalog_series = _cached_aggregate(
        "popular_series",
        ctx.scope,
        lambda: [
            ((int(series_id), str(series_name)), float(count))
            for series_id, series_name, count in (
                Movie.select(MovieSeries.id, MovieSeries.name, fn.COUNT(Movie.id))
                .join(MovieSeries, JOIN.INNER, on=(Movie.series == MovieSeries.id))
                .where(*_scope_movie_conditions(ctx.scope))
                .group_by(MovieSeries.id, MovieSeries.name)
                .having(fn.COUNT(Movie.id) >= COLD_START_MIN_SERIES_MOVIES)
                .order_by(fn.COUNT(Movie.id).desc(), MovieSeries.id.asc())
                .limit(40)
                .tuples()
            )
        ],
    )
    fallback_candidates = [item for item in catalog_series if item[0][0] not in seen_ids]
    for series_id, series_name in _shuffle_weighted_anchors(fallback_candidates, ctx.rng):
        seen_ids.add(series_id)
        yield (series_id, series_name)


def _build_series_deep_dive_shelf(
    ctx: _RoamContext,
    *,
    preferred_shelf_key: str | None = None,
) -> _BuiltShelf | None:
    preferred_series_id = _parse_int_anchor(preferred_shelf_key, SHELF_TYPE_SERIES_DEEP_DIVE)
    preferred: tuple[int, str] | None = None
    if preferred_series_id is not None:
        series = MovieSeries.get_or_none(MovieSeries.id == preferred_series_id)
        if series is not None:
            preferred = (int(series.id), str(series.name))

    for series_id, series_name in _iter_anchors(
        ctx,
        preferred,
        _series_anchors(ctx),
        lambda item: f"{SHELF_TYPE_SERIES_DEEP_DIVE}:{item[0]}",
    ):
        base_query = Movie.select(Movie.id).where(
            Movie.series == series_id,
            *_scope_movie_conditions(ctx.scope, exclude_watched=ctx.exclude_watched),
        )
        selected_ids, actors_by_movie_id = _sample_diverse_from_query(ctx, base_query)
        if not selected_ids:
            continue
        return _BuiltShelf(
            shelf_key=f"{SHELF_TYPE_SERIES_DEEP_DIVE}:{series_id}",
            shelf_type=SHELF_TYPE_SERIES_DEEP_DIVE,
            title=translate("discovery.roam.shelf.series_deep_dive.title", series=series_name),
            subtitle=translate(
                "discovery.roam.shelf.series_deep_dive.subtitle", series=series_name
            ),
            anchor_type="series",
            anchor_id=series_id,
            anchor_label=series_name,
            movie_ids=selected_ids,
            actors_by_movie_id=actors_by_movie_id,
        )
    return None


def _parse_creator_anchor(shelf_key: str | None) -> tuple[str, str] | None:
    if not shelf_key or not shelf_key.startswith(f"{SHELF_TYPE_CREATOR_EXPLORE}:"):
        return None
    parts = shelf_key.split(":", 2)
    if len(parts) != 3:
        return None
    _, kind, name = parts
    normalized_name = name.strip()
    if kind not in {"director", "maker"} or not normalized_name:
        return None
    return kind, normalized_name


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


def _build_creator_explore_shelf(
    ctx: _RoamContext,
    *,
    preferred_shelf_key: str | None = None,
) -> _BuiltShelf | None:
    preferred = _parse_creator_anchor(preferred_shelf_key)
    for kind, name in _iter_anchors(
        ctx,
        preferred,
        _creator_anchors(ctx),
        lambda item: f"{SHELF_TYPE_CREATOR_EXPLORE}:{item[0]}:{item[1]}",
    ):
        field = Movie.director_name if kind == "director" else Movie.maker_name
        base_query = Movie.select(Movie.id).where(
            field == name,
            *_scope_movie_conditions(ctx.scope, exclude_watched=ctx.exclude_watched),
        )
        selected_ids, actors_by_movie_id = _sample_diverse_from_query(ctx, base_query)
        if not selected_ids:
            continue
        return _BuiltShelf(
            shelf_key=f"{SHELF_TYPE_CREATOR_EXPLORE}:{kind}:{name}",
            shelf_type=SHELF_TYPE_CREATOR_EXPLORE,
            title=translate(
                f"discovery.roam.shelf.creator_explore.{kind}.title", creator=name
            ),
            subtitle=translate(
                f"discovery.roam.shelf.creator_explore.{kind}.subtitle", creator=name
            ),
            anchor_type=kind,
            anchor_id=None,
            anchor_label=name,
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


def _get_year_heat_band(
    scope: RoamScope,
    year: int,
    year_movie_count: int,
) -> tuple[int, int] | None:
    """获取某年份的 P60–P95 热度区间（6 小时内存 TTL 缓存，按条目原地更新避免键泄漏）。"""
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
        band: tuple[int, int] | None = None
    else:
        p60_index = int((len(positive_heats) - 1) * 0.60)
        p95_index = int((len(positive_heats) - 1) * 0.95)
        band = (positive_heats[p60_index], positive_heats[p95_index])

    with _CACHE_LOCK:
        _ERA_HEAT_BAND_CACHE[cache_key] = (now, year_movie_count, band)
    return band


def _build_era_gems_shelf(
    ctx: _RoamContext,
    *,
    preferred_shelf_key: str | None = None,
) -> _BuiltShelf | None:
    counts_by_year = _year_counts(ctx.scope)
    if not counts_by_year:
        return None

    current_year = runtime_now().year
    preferred_year = _parse_int_anchor(preferred_shelf_key, SHELF_TYPE_ERA_GEMS)
    preferred = preferred_year if preferred_year in counts_by_year else None

    eligible_years = [
        year for year, count in counts_by_year.items() if count >= ERA_GEMS_MIN_YEAR_MOVIES
    ] or list(counts_by_year.keys())
    historical = sorted(year for year in eligible_years if year < current_year)
    recent = sorted(year for year in eligible_years if year >= current_year)
    ctx.rng.shuffle(historical)
    ctx.rng.shuffle(recent)

    for year in _iter_anchors(
        ctx,
        preferred,
        iter(historical + recent),
        lambda value: f"{SHELF_TYPE_ERA_GEMS}:{value}",
    ):
        year_base = Movie.select(Movie.id).where(
            Movie.release_date >= datetime(year, 1, 1),
            Movie.release_date < datetime(year + 1, 1, 1),
            *_scope_movie_conditions(ctx.scope, exclude_watched=ctx.exclude_watched),
        )
        band = _get_year_heat_band(ctx.scope, year, counts_by_year[year])
        selected_ids: list[int] = []
        actors_by_movie_id: dict[int, list[int]] = {}
        if band is not None:
            p60, p95 = band
            selected_ids, actors_by_movie_id = _sample_diverse_from_query(
                ctx,
                year_base.clone().where(Movie.heat >= p60, Movie.heat <= p95),
            )
        if not selected_ids:
            # 热度全为 0 或分位带已被看光时，温和回退到该年份的全部合格影片。
            selected_ids, actors_by_movie_id = _sample_diverse_from_query(ctx, year_base)
        if not selected_ids:
            continue
        return _BuiltShelf(
            shelf_key=f"{SHELF_TYPE_ERA_GEMS}:{year}",
            shelf_type=SHELF_TYPE_ERA_GEMS,
            title=translate("discovery.roam.shelf.era_gems.title", year=year),
            subtitle=translate("discovery.roam.shelf.era_gems.subtitle", year=year),
            anchor_type="year",
            anchor_id=year,
            anchor_label=str(year),
            movie_ids=selected_ids,
            actors_by_movie_id=actors_by_movie_id,
        )
    return None


def _build_dusty_library_shelf(
    ctx: _RoamContext,
    *,
    min_items: int = 1,
) -> _BuiltShelf | None:
    if SHELF_TYPE_DUSTY_LIBRARY in ctx.excluded_shelf_keys:
        return None
    # 吃灰片库的核心定义是「本地可播、从未看过且不在最近浏览里」，全部下推到 SQL 过滤。
    pool_limit = max(ctx.items_per_shelf * 8, 96)
    query = _apply_sql_exclusions(
        Movie.select(Movie.id, fn.MIN(Media.created_at).alias("oldest_media_at"))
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
        query.group_by(Movie.id)
        .order_by(fn.MIN(Media.created_at).asc(), Movie.id.asc())
        .limit(pool_limit)
        .tuples()
    )
    ordered_ids = [
        int(movie_id)
        for movie_id, _oldest_at in rows
        if int(movie_id) not in ctx.excluded_movie_ids
    ]
    if not ordered_ids:
        return None

    # 保持「更早入库优先」的同时加轻微扰动，让刷新仍能换出不同的老存货。
    jitter_band = max(4, min(len(ordered_ids) // 3, ctx.items_per_shelf))
    perturbed = [
        (index + ctx.rng.uniform(0.0, float(jitter_band)), movie_id)
        for index, movie_id in enumerate(ordered_ids)
    ]
    perturbed.sort(key=lambda item: item[0])
    candidate_ids = [movie_id for _, movie_id in perturbed]

    selected_ids, actors_by_movie_id = _select_diverse_movies(
        candidate_ids,
        limit=ctx.items_per_shelf,
        excluded_movie_ids=ctx.excluded_movie_ids,
        global_actress_counts=ctx.global_actress_counts,
        soft_avoid_actress_ids=ctx.soft_avoid_actresses,
    )
    if len(selected_ids) < min_items:
        return None
    return _BuiltShelf(
        shelf_key=SHELF_TYPE_DUSTY_LIBRARY,
        shelf_type=SHELF_TYPE_DUSTY_LIBRARY,
        title=translate("discovery.roam.shelf.dusty_library.title"),
        subtitle=translate("discovery.roam.shelf.dusty_library.subtitle"),
        anchor_type="dusty",
        anchor_id=None,
        anchor_label=None,
        movie_ids=selected_ids,
        actors_by_movie_id=actors_by_movie_id,
    )


def _niche_actress_pool(scope: RoamScope) -> list[int]:
    """按当前作用域（all / playable）直接统计未订阅少产女优池，避免跨作用域误算与全表重聚合。"""
    return _cached_aggregate(
        "niche_actresses",
        scope,
        lambda: [
            int(actor_id)
            for (actor_id,) in (
                MovieActor.select(Actor.id)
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


def _build_niche_actress_shelf(ctx: _RoamContext) -> _BuiltShelf | None:
    if SHELF_TYPE_NICHE_ACTRESS in ctx.excluded_shelf_keys:
        return None

    all_niche_actor_ids = list(_niche_actress_pool(ctx.scope))
    if not all_niche_actor_ids:
        return None

    if ctx.soft_avoid_actresses:
        fresh_actor_ids = [
            actor_id
            for actor_id in all_niche_actor_ids
            if actor_id not in ctx.soft_avoid_actresses
        ]
        actor_pool = fresh_actor_ids or all_niche_actor_ids
    else:
        actor_pool = all_niche_actor_ids

    ctx.rng.shuffle(actor_pool)
    sampled_actor_ids = actor_pool[: max(ctx.items_per_shelf * 5, 60)]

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

    candidate_ids: list[int] = []
    for actor_id in sampled_actor_ids:
        actor_movies = movies_by_actor.get(actor_id)
        if not actor_movies:
            continue
        actor_movies.sort(key=lambda item: (-item[1], item[0]))
        picked_movie_id, _ = ctx.rng.choice(actor_movies[:3])
        candidate_ids.append(picked_movie_id)

    selected_ids, actors_by_movie_id = _select_diverse_movies(
        candidate_ids,
        limit=ctx.items_per_shelf,
        excluded_movie_ids=ctx.excluded_movie_ids,
        global_actress_counts=ctx.global_actress_counts,
        soft_avoid_actress_ids=ctx.soft_avoid_actresses,
    )
    if not selected_ids:
        return None
    return _BuiltShelf(
        shelf_key=SHELF_TYPE_NICHE_ACTRESS,
        shelf_type=SHELF_TYPE_NICHE_ACTRESS,
        title=translate("discovery.roam.shelf.niche_actress.title"),
        subtitle=translate("discovery.roam.shelf.niche_actress.subtitle"),
        anchor_type="niche_actress",
        anchor_id=None,
        anchor_label=None,
        movie_ids=selected_ids,
        actors_by_movie_id=actors_by_movie_id,
    )


def _build_blind_box_shelf(ctx: _RoamContext) -> _BuiltShelf | None:
    if SHELF_TYPE_BLIND_BOX in ctx.excluded_shelf_keys:
        return None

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
        _probe(min_id, max(ctx.items_per_shelf * 15, 300))
    else:
        probe_window = max(ctx.items_per_shelf * 3, 40)
        for _ in range(BLIND_BOX_PROBE_COUNT):
            _probe(ctx.rng.randint(min_id, max_id), probe_window)
        if len(probed) < ctx.items_per_shelf * 2:
            _probe(min_id, probe_window * 2)

    if not probed:
        return None

    tiers: tuple[list[int], list[int], list[int]] = ([], [], [])
    for movie_id in sorted(probed):
        has_cover, heat = probed[movie_id]
        tier_index = 0 if (has_cover and heat > 0) else (1 if (has_cover or heat > 0) else 2)
        tiers[tier_index].append(movie_id)
    for tier in tiers:
        ctx.rng.shuffle(tier)
    candidate_ids = tiers[0] + tiers[1] + tiers[2]

    selected_ids, actors_by_movie_id = _select_diverse_movies(
        candidate_ids,
        limit=ctx.items_per_shelf,
        excluded_movie_ids=ctx.excluded_movie_ids,
        global_actress_counts=ctx.global_actress_counts,
        soft_avoid_actress_ids=ctx.soft_avoid_actresses,
    )
    if not selected_ids:
        return None
    return _BuiltShelf(
        shelf_key=SHELF_TYPE_BLIND_BOX,
        shelf_type=SHELF_TYPE_BLIND_BOX,
        title=translate("discovery.roam.shelf.blind_box.title"),
        subtitle=translate("discovery.roam.shelf.blind_box.subtitle"),
        anchor_type="blind_box",
        anchor_id=None,
        anchor_label=None,
        movie_ids=selected_ids,
        actors_by_movie_id=actors_by_movie_id,
    )


def _build_visual_crossover_shelf(ctx: _RoamContext) -> _BuiltShelf | None:
    """可选视觉跨界货架：仅在图搜启用时查询已索引剧情图向量，未启用时绝不接触 Qdrant。"""
    if not image_search_enabled() or SHELF_TYPE_VISUAL_CROSSOVER in ctx.excluded_shelf_keys:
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
        search_limit = max(ctx.items_per_shelf * 3, 40)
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
        logger.warning("片库漫游跳过画面氛围跨界货架 detail={}", exc)
        return None

    if not hit_scores:
        return None

    eligible_ids = sorted(
        int(movie_id)
        for (movie_id,) in Movie.select(Movie.id)
        .where(
            Movie.id.in_(list(hit_scores)),
            *_scope_movie_conditions(ctx.scope, exclude_watched=ctx.exclude_watched),
        )
        .tuples()
    )
    if not eligible_ids:
        return None

    seed_actors = load_movie_diversity_actor_ids(sorted(matched_seed_movie_ids))
    hard_excluded_actresses = {
        actor_id for actor_ids in seed_actors.values() for actor_id in actor_ids
    }
    ranked_candidates = sorted(
        eligible_ids,
        key=lambda movie_id: (hit_scores[movie_id] + ctx.rng.uniform(0.0, 0.05), movie_id),
        reverse=True,
    )
    selected_ids, actors_by_movie_id = _select_diverse_movies(
        ranked_candidates,
        limit=ctx.items_per_shelf,
        excluded_movie_ids=ctx.excluded_movie_ids,
        global_actress_counts=ctx.global_actress_counts,
        hard_excluded_actress_ids=hard_excluded_actresses,
        soft_avoid_actress_ids=ctx.soft_avoid_actresses,
    )
    if not selected_ids:
        return None
    return _BuiltShelf(
        shelf_key=SHELF_TYPE_VISUAL_CROSSOVER,
        shelf_type=SHELF_TYPE_VISUAL_CROSSOVER,
        title=translate("discovery.roam.shelf.visual_crossover.title"),
        subtitle=translate("discovery.roam.shelf.visual_crossover.subtitle"),
        anchor_type="visual",
        anchor_id=None,
        anchor_label=None,
        movie_ids=selected_ids,
        actors_by_movie_id=actors_by_movie_id,
    )


_SHELF_BUILDERS: dict[str, Callable[..., _BuiltShelf | None]] = {
    SHELF_TYPE_TAG_NEW_FACES: lambda ctx, pref, _dmin: _build_tag_new_faces_shelf(
        ctx, preferred_shelf_key=pref
    ),
    SHELF_TYPE_SERIES_DEEP_DIVE: lambda ctx, pref, _dmin: _build_series_deep_dive_shelf(
        ctx, preferred_shelf_key=pref
    ),
    SHELF_TYPE_CREATOR_EXPLORE: lambda ctx, pref, _dmin: _build_creator_explore_shelf(
        ctx, preferred_shelf_key=pref
    ),
    SHELF_TYPE_ERA_GEMS: lambda ctx, pref, _dmin: _build_era_gems_shelf(
        ctx, preferred_shelf_key=pref
    ),
    SHELF_TYPE_DUSTY_LIBRARY: lambda ctx, _pref, dmin: _build_dusty_library_shelf(
        ctx, min_items=dmin
    ),
    SHELF_TYPE_NICHE_ACTRESS: lambda ctx, _pref, _dmin: _build_niche_actress_shelf(ctx),
    SHELF_TYPE_BLIND_BOX: lambda ctx, _pref, _dmin: _build_blind_box_shelf(ctx),
    SHELF_TYPE_VISUAL_CROSSOVER: lambda ctx, _pref, _dmin: _build_visual_crossover_shelf(ctx),
}


def _require_valid_shelf_type(shelf_type: str) -> None:
    if shelf_type not in VALID_SHELF_TYPES:
        raise ApiError(
            422,
            "invalid_roam_filter",
            translate("errors.invalid_roam_filter", default="Invalid roam filter"),
            {"shelf_type": shelf_type},
        )


def _build_shelf_by_type(
    shelf_type: str,
    ctx: _RoamContext,
    *,
    preferred_shelf_key: str | None = None,
    dusty_min_items: int = 1,
) -> _BuiltShelf | None:
    _require_valid_shelf_type(shelf_type)
    return _SHELF_BUILDERS[shelf_type](ctx, preferred_shelf_key, dusty_min_items)


def _empty_shelf_resource(shelf_type: str, shelf_key: str | None) -> RoamShelfResource:
    anchor_type, title_key, subtitle_key, preserve_key = _EMPTY_SHELF_SPECS[shelf_type]
    return RoamShelfResource(
        shelf_key=(shelf_key or shelf_type) if preserve_key else shelf_type,
        shelf_type=shelf_type,
        title=translate(title_key),
        subtitle=translate(subtitle_key),
        anchor_type=anchor_type,
        items=[],
    )


def _create_roam_context(
    *,
    scope: RoamScope,
    exclude_watched: bool,
    prefer_new_faces: bool,
    items_per_shelf: int,
    seed: int | None,
    exclude_movie_ids: Sequence[int],
    excluded_shelf_keys: set[str],
    track_global_actresses: bool,
) -> tuple[int, _RoamContext]:
    resolved_seed = _resolve_seed(seed)
    ctx = _RoamContext(
        scope=scope,
        exclude_watched=exclude_watched,
        prefer_new_faces=prefer_new_faces,
        items_per_shelf=items_per_shelf,
        rng=random.Random(resolved_seed),
        taste=load_taste_signals(),
        session_excluded_movie_ids={int(movie_id) for movie_id in exclude_movie_ids},
        global_used_movie_ids=set(),
        global_actress_counts=defaultdict(int) if track_global_actresses else None,
        excluded_shelf_keys=excluded_shelf_keys,
    )
    return resolved_seed, ctx


def _plan_shelf_order(scope: RoamScope, rng: random.Random) -> list[str]:
    """按作用域排布货架顺序，平衡偏好发掘与角落探索。"""
    anchored_group = [
        SHELF_TYPE_TAG_NEW_FACES,
        SHELF_TYPE_SERIES_DEEP_DIVE,
        SHELF_TYPE_CREATOR_EXPLORE,
    ]
    discovery_group = [
        SHELF_TYPE_ERA_GEMS,
        SHELF_TYPE_NICHE_ACTRESS,
        SHELF_TYPE_BLIND_BOX,
    ]
    rng.shuffle(anchored_group)
    rng.shuffle(discovery_group)

    order: list[str] = []
    if scope == "playable":
        order.append(SHELF_TYPE_DUSTY_LIBRARY)
    else:
        discovery_group.insert(1, SHELF_TYPE_DUSTY_LIBRARY)

    for index in range(max(len(anchored_group), len(discovery_group))):
        if index < len(anchored_group):
            order.append(anchored_group[index])
        if index < len(discovery_group):
            order.append(discovery_group[index])

    if image_search_enabled():
        order.insert(min(2, len(order)), SHELF_TYPE_VISUAL_CROSSOVER)
    return order


def _commit_shelf(ctx: _RoamContext, shelf: _BuiltShelf) -> None:
    ctx.excluded_shelf_keys.add(shelf.shelf_key)
    ctx.global_used_movie_ids.update(shelf.movie_ids)
    if ctx.global_actress_counts is not None:
        for movie_id in shelf.movie_ids:
            for actor_id in shelf.actors_by_movie_id.get(movie_id, []):
                ctx.global_actress_counts[actor_id] += 1


def _hydrate_shelves(built_shelves: Sequence[_BuiltShelf]) -> list[RoamShelfResource]:
    all_movie_ids = [movie_id for shelf in built_shelves for movie_id in shelf.movie_ids]
    cards_by_id = load_movie_cards_by_ids(all_movie_ids, exclude_blacklisted=True)
    resources: list[RoamShelfResource] = []
    for shelf in built_shelves:
        items = [cards_by_id[mid] for mid in shelf.movie_ids if mid in cards_by_id]
        if not items:
            continue
        resources.append(
            RoamShelfResource(
                shelf_key=shelf.shelf_key,
                shelf_type=shelf.shelf_type,
                title=shelf.title,
                subtitle=shelf.subtitle,
                anchor_type=shelf.anchor_type,
                anchor_id=shelf.anchor_id,
                anchor_label=shelf.anchor_label,
                items=items,
            )
        )
    return resources


def build_roam(request: RoamRequest) -> RoamResponseResource:
    resolved_seed, ctx = _create_roam_context(
        scope=request.scope,
        exclude_watched=request.exclude_watched,
        prefer_new_faces=request.prefer_new_faces,
        items_per_shelf=request.items_per_shelf,
        seed=request.seed,
        exclude_movie_ids=request.exclude_movie_ids,
        excluded_shelf_keys=set(request.exclude_shelf_keys),
        track_global_actresses=True,
    )

    built_shelves: list[_BuiltShelf] = []
    dusty_min_items = (
        1
        if request.scope == "playable"
        else min(DUSTY_LIBRARY_MIN_ITEMS_FOR_ALL_SCOPE, request.items_per_shelf)
    )

    for shelf_type in _plan_shelf_order(request.scope, ctx.rng):
        if len(built_shelves) >= request.shelf_count:
            break
        shelf = _build_shelf_by_type(shelf_type, ctx, dusty_min_items=dusty_min_items)
        if shelf is None or not shelf.movie_ids:
            continue
        _commit_shelf(ctx, shelf)
        built_shelves.append(shelf)

    # 第一轮未能凑满目标货架数时，尝试用不同锚点补充可锚定货架。
    if len(built_shelves) < request.shelf_count:
        extra_types = list(ANCHORED_SHELF_TYPES)
        ctx.rng.shuffle(extra_types)
        while len(built_shelves) < request.shelf_count:
            added_in_round = False
            for shelf_type in extra_types:
                if len(built_shelves) >= request.shelf_count:
                    break
                shelf = _build_shelf_by_type(shelf_type, ctx)
                if shelf is None or not shelf.movie_ids:
                    continue
                _commit_shelf(ctx, shelf)
                built_shelves.append(shelf)
                added_in_round = True
            if not added_in_round:
                break

    return RoamResponseResource(
        seed=resolved_seed,
        scope=request.scope,
        exclude_watched=request.exclude_watched,
        prefer_new_faces=request.prefer_new_faces,
        shelves=_hydrate_shelves(built_shelves),
    )


def refresh_shelf(request: RoamShelfRefreshRequest) -> RoamShelfResource:
    _require_valid_shelf_type(request.shelf_type)

    excluded_shelf_keys: set[str] = set()
    preferred_shelf_key: str | None = None
    if request.change_anchor and request.shelf_key and request.shelf_type in ANCHORED_SHELF_TYPES:
        excluded_shelf_keys.add(request.shelf_key)
    elif not request.change_anchor and request.shelf_key:
        preferred_shelf_key = request.shelf_key

    _, ctx = _create_roam_context(
        scope=request.scope,
        exclude_watched=request.exclude_watched,
        prefer_new_faces=request.prefer_new_faces,
        items_per_shelf=request.items_per_shelf,
        seed=request.seed,
        exclude_movie_ids=request.exclude_movie_ids,
        excluded_shelf_keys=excluded_shelf_keys,
        track_global_actresses=False,
    )

    built = _build_shelf_by_type(
        request.shelf_type,
        ctx,
        preferred_shelf_key=preferred_shelf_key,
        dusty_min_items=1,
    )
    if built is None or not built.movie_ids:
        return _empty_shelf_resource(request.shelf_type, request.shelf_key)

    hydrated = _hydrate_shelves([built])
    return hydrated[0] if hydrated else _empty_shelf_resource(request.shelf_type, built.shelf_key)
