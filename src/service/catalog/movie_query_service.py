"""影片只读查询、筛选、排序与列表卡片装配。

本模块不依赖 ``collections``、``discovery`` 或 ``transfers``，可被它们无环复用。
"""

from __future__ import annotations

import operator
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import reduce

from peewee import JOIN, SQL, Case, fn

from src.common import normalize_movie_number, parse_movie_number_from_text
from src.common.errors import ApiError
from src.common.han_variants import han_script_variants
from src.common.runtime_time import runtime_now, utc_now_for_db
from src.common.text_search import split_search_terms
from src.model import (
    Actor,
    Media,
    MediaMediaTag,
    MediaProgress,
    Movie,
    MovieActor,
    MovieRating,
    MovieSeries,
    MovieTag,
    RatingDimension,
    Subtitle,
    Tag,
    get_database,
)
from src.schema.catalog.movies import (
    MovieActorCountBucket,
    MovieActorSubscriptionStatus,
    MovieCollectionType,
    MovieInteractionDistributionResource,
    MovieInteractionFilterOptionsResource,
    MovieListItemResource,
    MovieListItemWithRatingResource,
    MovieListStatus,
    MovieMakerOptionResource,
    MovieNumberParseResponse,
    MovieNumberSource,
    MovieSeriesOptionResource,
    MovieSubtitleStatus,
    MovieWatchProgressResource,
    MovieWatchStatus,
    TagMatchMode,
)
from src.schema.common.pagination import PageResponse
from src.service.catalog import rating_service
from src.service.catalog.plugin_sources import MovieStatsSourceService
from src.service.helpers import (
    apply_numeric_range_filters,
    build_ordered_expressions,
    movie_number_search_target,
    normalized_number_contains,
    playable_exists_expression,
    resolve_sort_expression,
    with_movie_card_relations,
)

# 已看口径：duration > 0、已看比例 >= 80%（position * 5 >= duration * 4）且距结尾 <= 600 秒。
WATCHED_REMAINING_SECONDS = 600
WATCHED_MIN_RATIO_NUMERATOR = 4
WATCHED_MIN_RATIO_DENOMINATOR = 5
WATCHING_MIN_POSITION_SECONDS = 10
DEFAULT_LIST_ACTOR_NAMES_LIMIT = 3

RESOLUTION_LEVELS = (
    ("8K", 7),
    ("4K", 6),
    ("2K", 5),
    ("1080P", 4),
    ("720P", 3),
    ("480P", 2),
    ("360P", 1),
)


def is_watch_finished(position_seconds: int, duration_seconds: int) -> bool:
    """按统一口径判断单条媒体进度是否算已看完。"""
    if duration_seconds <= 0:
        return False
    if position_seconds * WATCHED_MIN_RATIO_DENOMINATOR < (
        duration_seconds * WATCHED_MIN_RATIO_NUMERATOR
    ):
        return False
    return duration_seconds - position_seconds <= WATCHED_REMAINING_SECONDS


def _finished_media_exists():
    return fn.EXISTS(
        Media.select(Media.id)
        .join(MediaProgress, JOIN.INNER, on=(MediaProgress.media == Media.id))
        .where(
            Media.movie == Movie.movie_number,
            Media.duration_seconds > 0,
            MediaProgress.position_seconds * WATCHED_MIN_RATIO_DENOMINATOR
            >= Media.duration_seconds * WATCHED_MIN_RATIO_NUMERATOR,
            Media.duration_seconds - MediaProgress.position_seconds
            <= WATCHED_REMAINING_SECONDS,
        )
    )


def _progress_media_exists():
    return fn.EXISTS(
        Media.select(Media.id)
        .join(MediaProgress, JOIN.INNER, on=(MediaProgress.media == Media.id))
        .where(
            Media.movie == Movie.movie_number,
            MediaProgress.position_seconds > WATCHING_MIN_POSITION_SECONDS,
        )
    )


def watch_status_expression(status: MovieWatchStatus):
    """返回影片列表可用的 EXISTS 过滤表达式；``ALL`` 返回 None。"""
    if status == MovieWatchStatus.WATCHED:
        return _finished_media_exists()
    if status == MovieWatchStatus.WATCHING:
        return _progress_media_exists() & ~_finished_media_exists()
    if status == MovieWatchStatus.UNWATCHED:
        return ~_progress_media_exists()
    return None


def attach_watch_progress(movies: Sequence[Movie]) -> None:
    """给当前页影片挂上最近一条媒体进度摘要（每页一次批量查询）。"""
    movie_numbers = {movie.movie_number for movie in movies if movie.movie_number}
    if not movie_numbers:
        return

    rows = (
        Media.select(
            Media.movie.alias("movie_number"),
            Media.id.alias("media_id"),
            Media.duration_seconds,
            MediaProgress.position_seconds,
            MediaProgress.last_watched_at,
        )
        .join(MediaProgress, JOIN.INNER, on=(MediaProgress.media == Media.id))
        .where(Media.movie.in_(movie_numbers))
        .order_by(
            MediaProgress.last_watched_at.is_null(),
            MediaProgress.last_watched_at.desc(),
            Media.id.desc(),
        )
        .dicts()
    )

    latest_rows: dict[str, dict] = {}
    finished_movie_numbers: set[str] = set()
    for row in rows:
        movie_number = row["movie_number"]
        latest_rows.setdefault(movie_number, row)
        if is_watch_finished(
            int(row["position_seconds"] or 0), int(row["duration_seconds"] or 0)
        ):
            finished_movie_numbers.add(movie_number)

    progress_by_movie = {
        movie_number: MovieWatchProgressResource(
            media_id=int(row["media_id"]),
            position_seconds=int(row["position_seconds"] or 0),
            duration_seconds=int(row["duration_seconds"] or 0),
            last_watched_at=row["last_watched_at"],
            finished=movie_number in finished_movie_numbers,
        )
        for movie_number, row in latest_rows.items()
    }
    for movie in movies:
        movie.watch_progress = progress_by_movie.get(movie.movie_number)


def attach_movie_list_actors(
    movies: Sequence[Movie], *, max_per_movie: int = DEFAULT_LIST_ACTOR_NAMES_LIMIT
) -> None:
    """为一批影片批量装配展示用演员名（女优优先、去重，默认最多 3 位）。"""
    movie_ids = list({movie.id for movie in movies if getattr(movie, "id", None)})
    if not movie_ids:
        for movie in movies:
            movie.actor_names = []
        return

    rows = (
        MovieActor.select(
            MovieActor.movie.alias("movie_id"),
            Actor.name,
            Actor.display_name_override,
            Actor.gender,
        )
        .join(Actor, JOIN.INNER, on=(MovieActor.actor == Actor.id))
        .where(MovieActor.movie.in_(movie_ids))
        .order_by(
            Case(None, [(Actor.gender == FEMALE_GENDER, 0)], 1),
            MovieActor.id.asc(),
        )
        .dicts()
    )
    names_by_movie_id: dict[int, list[str]] = {}
    seen_by_movie_id: dict[int, set[str]] = {}
    for row in rows:
        movie_id = int(row["movie_id"])
        names = names_by_movie_id.setdefault(movie_id, [])
        if len(names) >= max_per_movie:
            continue
        display_name = (
            (row["display_name_override"] or "").strip()
            or (row["name"] or "").strip()
        )
        if not display_name:
            continue
        seen = seen_by_movie_id.setdefault(movie_id, set())
        if display_name in seen:
            continue
        seen.add(display_name)
        names.append(display_name)

    for movie in movies:
        movie.actor_names = names_by_movie_id.get(movie.id, [])


def attach_movie_list_media(movies: Sequence[Movie]) -> None:
    """为一批影片批量装配媒体摘要、``can_play``、演员名与观看进度。"""
    from src.service.playback.media_read_service import list_movie_media_summaries

    summaries = list_movie_media_summaries([movie.movie_number for movie in movies])
    for movie in movies:
        movie.media_items = summaries.get(movie.movie_number, [])
        movie.media_count = len(movie.media_items)
        movie.can_play = any(media.valid for media in movie.media_items)
    attach_watch_progress(movies)
    attach_movie_list_actors(movies)


def hydrate_movie_cards(movies: Sequence[Movie]) -> list[MovieListItemResource]:
    """统一影片卡片装配入口：批量挂媒体摘要与观看进度并序列化为卡片资源。"""
    attach_movie_list_media(movies)
    return MovieListItemResource.from_items(movies)


def load_movie_cards_by_ids(
    movie_ids: Sequence[int],
    *,
    exclude_blacklisted: bool = False,
) -> dict[int, MovieListItemResource]:
    """按影片 ID 批量加载并装配卡片资源，供推荐、榜单等场景复用。"""
    unique_ids = [int(movie_id) for movie_id in dict.fromkeys(movie_ids)]
    if not unique_ids:
        return {}
    movie_query, _thin_cover_alias = with_movie_card_relations(Movie.select(Movie))
    movie_query = movie_query.where(Movie.id.in_(unique_ids))
    if exclude_blacklisted:
        movie_query = movie_query.where(Movie.is_blacklisted == False)
    movies = list(movie_query)
    return {resource.id: resource for resource in hydrate_movie_cards(movies)}


def resolution_level_expression():
    """4K/8K 按宽度、较低档位按高度判断，返回可聚合的档位序号。"""
    width = fn.split_part(Media.resolution, "x", 1).cast("int")
    height = fn.split_part(Media.resolution, "x", 2).cast("int")
    return Case(
        None,
        (
            ((width <= 0) | (height <= 0), 0),
            (width >= 7680, 7),
            (width >= 3840, 6),
            (height >= 1440, 5),
            (height >= 1080, 4),
            (height >= 720, 3),
            (height >= 480, 2),
            (height >= 360, 1),
        ),
        0,
    )


def resolution_interval(
    resolution: str | None, *, error_code: str = "invalid_playlist_filter"
) -> tuple[int | None, int | None]:
    """解析分辨率筛选档位为 ``[threshold, upper)`` 档位序号区间；非法档位抛 422。"""
    if resolution is None:
        return (None, None)
    normalized = resolution.strip().lower()
    for index, (label, threshold) in enumerate(RESOLUTION_LEVELS):
        if label.lower() == normalized:
            upper = RESOLUTION_LEVELS[index - 1][1] if index > 0 else None
            return (threshold, upper)
    raise ApiError(
        422,
        error_code,
        "Invalid resolution filter",
        {"resolution": resolution},
    )


def resolution_exists_expression(
    resolution: str, *, error_code: str = "invalid_playlist_filter"
):
    """构造「影片最高分辨率落在档位区间」的 EXISTS 子查询。"""
    threshold, upper = resolution_interval(resolution, error_code=error_code)
    level_expression = resolution_level_expression()
    having_conditions = [fn.MAX(level_expression) >= threshold]
    if upper is not None:
        having_conditions.append(fn.MAX(level_expression) < upper)
    return fn.EXISTS(
        Media.select(fn.COUNT(Media.id))
        .where(
            Media.movie == Movie.movie_number,
            Media.valid == True,
            Media.resolution.regexp(r"^\d+x\d+$"),
        )
        .group_by(Media.movie)
        .having(*having_conditions)
    )


def dedup_movie_number_keys(
    movie_numbers: list[str],
) -> tuple[list[str], dict[str, str]]:
    """批量入参按归一化匹配键去重（兼容 FC2-PPV 别名与大小写，纯数字保留分隔符）。"""
    ordered_keys: list[str] = []
    display_by_key: dict[str, str] = {}
    for movie_number in movie_numbers:
        raw = (movie_number or "").strip()
        key = normalize_movie_number(raw) or raw.upper()
        if not key or key in display_by_key:
            continue
        display_by_key[key] = movie_number
        ordered_keys.append(key)
    return ordered_keys, display_by_key


@dataclass(frozen=True)
class MovieListFilter:
    """影片列表与计数的统一筛选参数对象。"""

    actor_id: int | None = None
    actor_ids: list[int] | None = None
    actor_match: TagMatchMode = TagMatchMode.OR
    actor_counts: list[MovieActorCountBucket] | None = None
    actor_subscription: MovieActorSubscriptionStatus = (
        MovieActorSubscriptionStatus.ALL
    )
    actor_age_min: int | None = None
    actor_age_max: int | None = None
    tag_ids: list[int] | None = None
    tag_match: TagMatchMode = TagMatchMode.OR
    exclude_tag_ids: list[int] | None = None
    media_tag_ids: list[int] | None = None
    media_tag_match: TagMatchMode = TagMatchMode.OR
    years: list[int] | None = None
    release_recent_days: int | None = None
    added_recent_days: int | None = None
    status: MovieListStatus = MovieListStatus.ALL
    statuses: list[MovieListStatus] | None = None
    status_match: TagMatchMode = TagMatchMode.OR
    watch_status: MovieWatchStatus = MovieWatchStatus.ALL
    watch_statuses: list[MovieWatchStatus] | None = None
    watch_match: TagMatchMode = TagMatchMode.OR
    subtitle_status: MovieSubtitleStatus = MovieSubtitleStatus.ALL
    collection_type: MovieCollectionType = MovieCollectionType.ALL
    series_id: int | None = None
    series_ids: list[int] | None = None
    director_name: str | None = None
    maker_name: str | None = None
    maker_names: list[str] | None = None
    number_source: MovieNumberSource = MovieNumberSource.ALL
    heat_min: int | None = None
    heat_max: int | None = None
    resolution: str | None = None
    resolutions: list[str] | None = None
    blacklisted: bool = False
    include_blacklisted: bool = False
    rated: bool = False
    library_id: int | None = None
    search_terms: Sequence[str] = ()

    @classmethod
    def resolve(
        cls, filters: MovieListFilter | None, kwargs: dict
    ) -> MovieListFilter:
        if filters is None:
            return cls(**kwargs)
        return replace(filters, **kwargs) if kwargs else filters


FEMALE_GENDER = 1

MOVIE_LIST_NULLABLE_SORT_FIELDS = {
    "release_date",
    "subscribed_at",
    "my_score",
}
MOVIE_LIST_SORT_FIELD_MAP = {
    "release_date": Movie.release_date,
    "added_at": Movie.id,
    "subscribed_at": Movie.subscribed_at,
    "heat": Movie.heat,
    "my_score": MovieRating.total_score,
}


def _movie_status_condition(status: MovieListStatus):
    if status == MovieListStatus.SUBSCRIBED:
        return Movie.is_subscribed == True
    if status == MovieListStatus.UNSUBSCRIBED:
        return Movie.is_subscribed == False
    if status == MovieListStatus.PLAYABLE:
        return playable_exists_expression()
    return None


def _combine_conditions(conditions: list, match_mode: TagMatchMode):
    combiner = operator.and_ if match_mode == TagMatchMode.AND else operator.or_
    return reduce(combiner, conditions)


def _effective_list(plural: list | None, singular, *, ignore=None) -> list:
    if plural is not None:
        return plural
    if singular is not None and singular != ignore:
        return [singular]
    return []


def filtered_movies_query(filters: MovieListFilter | None = None, **kwargs):
    """构建影片列表基础筛选查询，供列表、计数与智能片单复用。"""
    f = MovieListFilter.resolve(filters, kwargs)
    if (
        f.actor_age_min is not None
        and f.actor_age_max is not None
        and f.actor_age_min > f.actor_age_max
    ):
        raise ApiError(
            422,
            "invalid_movie_filter",
            "actor_age_min 不能大于 actor_age_max",
            {"actor_age_min": f.actor_age_min, "actor_age_max": f.actor_age_max},
        )
    if any(
        age is not None and (age < 0 or age > 200)
        for age in (f.actor_age_min, f.actor_age_max)
    ):
        raise ApiError(
            422,
            "invalid_movie_filter",
            "actor_age 超出可用范围",
            {"actor_age_min": f.actor_age_min, "actor_age_max": f.actor_age_max},
        )
    if f.years and any(year < 1 or year > 9998 for year in f.years):
        raise ApiError(
            422,
            "invalid_movie_filter",
            "year 超出可用范围",
            {"year": f.years},
        )
    if any(
        days is not None and (days < 1 or days > 3650)
        for days in (f.release_recent_days, f.added_recent_days)
    ):
        raise ApiError(
            422,
            "invalid_movie_filter",
            "recent_days 超出可用范围",
            {
                "release_recent_days": f.release_recent_days,
                "added_recent_days": f.added_recent_days,
            },
        )

    filtered_query = Movie.select()
    if f.blacklisted or not f.include_blacklisted:
        filtered_query = filtered_query.where(Movie.is_blacklisted == f.blacklisted)
    if f.rated:
        filtered_query = filtered_query.where(
            Movie.id.in_(rating_service.rated_movie_ids())
        )
    if f.library_id is not None:
        filtered_query = filtered_query.where(
            fn.EXISTS(
                Media.select(Media.id).where(
                    Media.movie == Movie.movie_number,
                    Media.library == f.library_id,
                    Media.match_status == Media.MATCH_STATUS_MATCHED,
                )
            )
        )
    actor_ids = (
        f.actor_ids
        if f.actor_ids is not None
        else ([f.actor_id] if f.actor_id is not None else None)
    )
    if actor_ids is not None:
        canonical_actor_ids = {
            actor.merged_into_id or actor.id
            for actor in Actor.select(Actor.id, Actor.merged_into).where(
                Actor.id.in_(actor_ids)
            )
        }
        actor_movie_ids = MovieActor.select(MovieActor.movie).where(
            MovieActor.actor.in_(canonical_actor_ids)
        )
        if f.actor_match == TagMatchMode.AND and canonical_actor_ids:
            actor_movie_ids = actor_movie_ids.group_by(MovieActor.movie).having(
                fn.COUNT(fn.DISTINCT(MovieActor.actor)) == len(canonical_actor_ids)
            )
        filtered_query = filtered_query.where(Movie.id.in_(actor_movie_ids))

    if f.actor_age_min is not None or f.actor_age_max is not None:
        age_having_conditions = []
        if f.actor_age_min is not None:
            min_cutoff = SQL("make_interval(years => %s)", [f.actor_age_min])
            age_having_conditions.append(
                fn.MIN(Actor.birthday) <= (Movie.release_date - min_cutoff)
            )
        if f.actor_age_max is not None:
            max_cutoff = SQL("make_interval(years => %s)", [f.actor_age_max + 1])
            age_having_conditions.append(
                fn.MIN(Actor.birthday) > (Movie.release_date - max_cutoff)
            )
        oldest_actress_movie_ids = (
            MovieActor.select(Movie.id)
            .join(Movie, on=(MovieActor.movie == Movie.id))
            .join(Actor, on=(MovieActor.actor == Actor.id))
            .where(
                Actor.gender == FEMALE_GENDER,
                Actor.birthday.is_null(False),
                Movie.release_date.is_null(False),
            )
            .group_by(Movie.id)
            .having(*age_having_conditions)
        )
        filtered_query = filtered_query.where(Movie.id.in_(oldest_actress_movie_ids))

    if f.tag_ids is not None:
        tagged_movie_ids = MovieTag.select(MovieTag.movie).where(
            MovieTag.tag.in_(f.tag_ids)
        )
        if f.tag_match == TagMatchMode.AND:
            tagged_movie_ids = tagged_movie_ids.group_by(MovieTag.movie).having(
                fn.COUNT(fn.DISTINCT(MovieTag.tag)) == len(f.tag_ids)
            )
        filtered_query = filtered_query.where(Movie.id.in_(tagged_movie_ids))

    if f.exclude_tag_ids:
        filtered_query = filtered_query.where(
            ~fn.EXISTS(
                MovieTag.select(MovieTag.id).where(
                    MovieTag.movie == Movie.id,
                    MovieTag.tag.in_(f.exclude_tag_ids),
                )
            )
        )

    if f.actor_counts:
        exact_counts = sorted(
            {
                int(bucket.value)
                for bucket in f.actor_counts
                if bucket != MovieActorCountBucket.FOUR_PLUS
            }
        )
        having_parts = []
        if exact_counts:
            having_parts.append(fn.COUNT(MovieActor.id).in_(exact_counts))
        if MovieActorCountBucket.FOUR_PLUS in f.actor_counts:
            having_parts.append(fn.COUNT(MovieActor.id) >= 4)
        if having_parts:
            filtered_query = filtered_query.where(
                Movie.id.in_(
                    MovieActor.select(MovieActor.movie)
                    .group_by(MovieActor.movie)
                    .having(reduce(operator.or_, having_parts))
                )
            )

    if f.actor_subscription == MovieActorSubscriptionStatus.SUBSCRIBED:
        filtered_query = filtered_query.where(
            fn.EXISTS(
                MovieActor.select(MovieActor.id)
                .join(Actor, JOIN.INNER, on=(MovieActor.actor == Actor.id))
                .where(MovieActor.movie == Movie.id, Actor.is_subscribed == True)
            )
        )
    elif f.actor_subscription == MovieActorSubscriptionStatus.UNSUBSCRIBED:
        filtered_query = filtered_query.where(
            fn.EXISTS(
                MovieActor.select(MovieActor.id).where(MovieActor.movie == Movie.id)
            )
            & ~fn.EXISTS(
                MovieActor.select(MovieActor.id)
                .join(Actor, JOIN.INNER, on=(MovieActor.actor == Actor.id))
                .where(MovieActor.movie == Movie.id, Actor.is_subscribed == True)
            )
        )

    if f.media_tag_ids is not None:
        matched_movie_ids = (
            MediaMediaTag.select(Media.movie)
            .join(Media, on=(MediaMediaTag.media == Media.id))
            .where(
                MediaMediaTag.tag.in_(f.media_tag_ids),
                Media.valid == True,
                Media.movie.is_null(False),
            )
            .group_by(Media.movie)
        )
        if f.media_tag_match == TagMatchMode.AND:
            matched_movie_ids = matched_movie_ids.having(
                fn.COUNT(fn.DISTINCT(MediaMediaTag.tag)) == len(f.media_tag_ids)
            )
        filtered_query = filtered_query.where(
            Movie.movie_number.in_(matched_movie_ids)
        )

    if f.years:
        filtered_query = filtered_query.where(
            reduce(
                operator.or_,
                (
                    (Movie.release_date >= datetime(year, 1, 1))
                    & (Movie.release_date < datetime(year + 1, 1, 1))
                    for year in f.years
                ),
            )
        )

    if f.release_recent_days is not None:
        release_start_date = runtime_now().date() - timedelta(
            days=f.release_recent_days
        )
        release_cutoff = datetime(
            release_start_date.year,
            release_start_date.month,
            release_start_date.day,
        )
        filtered_query = filtered_query.where(Movie.release_date >= release_cutoff)

    if f.added_recent_days is not None:
        added_cutoff = utc_now_for_db() - timedelta(days=f.added_recent_days)
        filtered_query = filtered_query.where(
            fn.EXISTS(
                Media.select(Media.id).where(
                    Media.movie == Movie.movie_number,
                    Media.valid == True,
                    Media.created_at >= added_cutoff,
                )
            )
        )

    for values, to_condition, match_mode in (
        (
            _effective_list(f.statuses, f.status, ignore=MovieListStatus.ALL),
            _movie_status_condition,
            f.status_match,
        ),
        (
            _effective_list(
                f.watch_statuses, f.watch_status, ignore=MovieWatchStatus.ALL
            ),
            watch_status_expression,
            f.watch_match,
        ),
    ):
        conditions = [cond for v in values if (cond := to_condition(v)) is not None]
        if conditions:
            filtered_query = filtered_query.where(
                _combine_conditions(conditions, match_mode)
            )

    if f.subtitle_status == MovieSubtitleStatus.HAS_SUBTITLE:
        filtered_query = filtered_query.where(
            fn.EXISTS(Subtitle.select(Subtitle.id).where(Subtitle.movie == Movie.id))
        )
    elif f.subtitle_status == MovieSubtitleStatus.NO_SUBTITLE:
        filtered_query = filtered_query.where(
            ~fn.EXISTS(Subtitle.select(Subtitle.id).where(Subtitle.movie == Movie.id))
        )

    if f.collection_type == MovieCollectionType.SINGLE:
        filtered_query = filtered_query.where(Movie.is_collection == False)
    series_ids = _effective_list(f.series_ids, f.series_id)
    if series_ids:
        filtered_query = filtered_query.where(Movie.series.in_(series_ids))
    if f.director_name is not None:
        filtered_query = filtered_query.where(Movie.director_name == f.director_name)
    maker_names = _effective_list(f.maker_names, f.maker_name)
    if maker_names:
        filtered_query = filtered_query.where(Movie.maker_name.in_(maker_names))
    if f.number_source == MovieNumberSource.FC2:
        filtered_query = filtered_query.where(Movie.movie_number.startswith("FC2"))
    elif f.number_source == MovieNumberSource.REGULAR:
        filtered_query = filtered_query.where(~(Movie.movie_number.startswith("FC2")))

    filtered_query = apply_numeric_range_filters(
        filtered_query,
        (("heat", Movie.heat, f.heat_min, f.heat_max),),
        error_code="invalid_movie_filter",
    )
    resolutions = _effective_list(f.resolutions, f.resolution)
    if resolutions:
        filtered_query = filtered_query.where(
            reduce(
                operator.or_,
                (
                    resolution_exists_expression(
                        value, error_code="invalid_movie_filter"
                    )
                    for value in resolutions
                ),
            )
        )
    if f.search_terms:
        filtered_query = filtered_query.where(_search_conditions(f.search_terms))
    return filtered_query


def _number_search_target(term: str):
    return movie_number_search_target(Movie.movie_number, term)


def _search_term_conditions(term: str) -> list:
    conditions = [
        Movie.title.contains(term),
        Movie.maker_name.contains(term),
        Movie.director_name.contains(term),
    ]
    number_condition = normalized_number_contains(Movie.movie_number, term)
    if number_condition is not None:
        conditions.append(number_condition)
    series_ids = [
        series.id
        for series in MovieSeries.select(MovieSeries.id).where(
            MovieSeries.name.contains(term)
        )
    ]
    if series_ids:
        conditions.append(Movie.series.in_(series_ids))
    variants = han_script_variants(term)
    actor_ids = [
        actor.id
        for actor in Actor.select(Actor.id).where(
            reduce(
                operator.or_,
                (
                    (Actor.name.contains(variant))
                    | (Actor.alias_name.contains(variant))
                    | (Actor.display_name_override.contains(variant))
                    for variant in variants
                ),
            )
            & Actor.merged_into.is_null()
        )
    ]
    if actor_ids:
        conditions.append(
            Movie.id.in_(
                MovieActor.select(MovieActor.movie).where(
                    MovieActor.actor.in_(actor_ids)
                )
            )
        )
    tag_ids = [
        tag.id for tag in Tag.select(Tag.id).where(Tag.name.contains(term))
    ]
    if tag_ids:
        conditions.append(
            Movie.id.in_(
                MovieTag.select(MovieTag.movie).where(MovieTag.tag.in_(tag_ids))
            )
        )
    return conditions


def _search_conditions(search_terms: Sequence[str]):
    return reduce(
        operator.and_,
        (
            reduce(operator.or_, _search_term_conditions(term))
            for term in search_terms
        ),
    )


def _search_score_expression(search_terms: Sequence[str]):
    term_scores = []
    for term in search_terms:
        conditions: list[tuple] = []
        number_expression, number_key = _number_search_target(term)
        if number_expression is not None:
            conditions.append((number_expression == number_key, 0))
            conditions.append(
                (fn.LEFT(number_expression, len(number_key)) == number_key, 1)
            )
        conditions.extend(
            [
                (fn.UPPER(Movie.title) == term.upper(), 2),
                (Movie.title.startswith(term), 3),
                (Movie.title.contains(term), 4),
            ]
        )
        term_scores.append(Case(None, conditions, default=5))
    return reduce(operator.add, term_scores)


def _build_movie_search_sort(search_terms: Sequence[str]) -> list:
    return [
        _search_score_expression(search_terms),
        *build_ordered_expressions(
            Movie.release_date, "desc", nullable=True, tie_breaker=Movie.id
        ),
    ]


def _parse_rating_dimension_sort(
    sort: str | None, *, error_code: str = "invalid_movie_filter"
) -> list | None:
    normalized = (sort or "").strip().lower()
    if not normalized.startswith("dimension_"):
        return None
    field_name, _, direction = normalized.partition(":")
    dimension_id_text = field_name.removeprefix("dimension_")
    if direction not in ("asc", "desc") or not dimension_id_text.isdigit():
        raise ApiError(422, error_code, "Invalid sort expression", {"sort": sort})
    dimension_id = int(dimension_id_text)
    if not RatingDimension.select(RatingDimension.id).where(
        RatingDimension.id == dimension_id
    ).exists():
        raise ApiError(422, error_code, "Invalid sort expression", {"sort": sort})
    return build_ordered_expressions(
        rating_service.dimension_score_expression(dimension_id),
        direction,
        nullable=True,
        tie_breaker=Movie.id,
    )


def needs_rating_join(sort: str | None) -> bool:
    normalized = (sort or "").strip().lower()
    return normalized.startswith(("my_score:", "dimension_"))


def build_movie_list_sort(
    sort: str | None,
    *,
    error_code: str = "invalid_movie_filter",
    allow_added_at: bool = False,
    extra_sort_builders: dict | None = None,
    default: Sequence | None = (Movie.movie_number.asc(),),
) -> Sequence | None:
    """解析 ``field:direction``（含 ``dimension_<id>:direction``）排序表达式。"""
    dimension_sort = _parse_rating_dimension_sort(sort, error_code=error_code)
    if dimension_sort is not None:
        return dimension_sort

    def _added_at_order(_field_name: str, direction: str) -> list:
        latest_media = Media.select(fn.MAX(Media.created_at)).where(
            Media.movie == Movie.movie_number
        )
        return build_ordered_expressions(
            latest_media, direction, nullable=True, tie_breaker=Movie.id
        )

    builders: dict = {}
    if allow_added_at:
        builders["added_at"] = _added_at_order
    if extra_sort_builders:
        builders.update(extra_sort_builders)

    field_map = dict(MOVIE_LIST_SORT_FIELD_MAP)
    for key in builders:
        field_map.setdefault(key, Movie.id)

    return resolve_sort_expression(
        sort,
        field_map,
        error_code=error_code,
        nullable_fields=MOVIE_LIST_NULLABLE_SORT_FIELDS,
        tie_breaker=Movie.id,
        default=list(default) if default is not None else None,
        extra_sort_builders=builders or None,
    )


def movie_list_query(
    filters: MovieListFilter | None = None,
    *,
    sort: str | None = None,
    **filter_kwargs,
):
    """补齐卡片关联、``can_play`` 与排序表达式的列表查询。"""
    f = MovieListFilter.resolve(filters, filter_kwargs)
    can_play_expression = playable_exists_expression().alias("can_play")
    query, _thin_cover_alias = with_movie_card_relations(
        filtered_movies_query(f).select(Movie, can_play_expression)
    )
    if needs_rating_join(sort):
        query = query.switch(Movie).join(
            MovieRating, JOIN.LEFT_OUTER, on=(MovieRating.movie == Movie.id)
        )
    if f.search_terms and (sort is None or not sort.strip()):
        order_by = _build_movie_search_sort(f.search_terms)
    else:
        statuses = _effective_list(f.statuses, f.status, ignore=MovieListStatus.ALL)
        order_by = build_movie_list_sort(
            sort, allow_added_at=MovieListStatus.PLAYABLE in statuses
        )
    return query.order_by(*order_by)


def count_movies(filters: MovieListFilter | None = None, **filter_kwargs) -> int:
    return filtered_movies_query(filters, **filter_kwargs).count()


def _list_movies_page(
    filters: MovieListFilter,
    *,
    sort: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> tuple[list[Movie], int]:
    start = max(page - 1, 0) * page_size
    total = count_movies(filters)
    movies = list(
        movie_list_query(filters, sort=sort).offset(start).limit(page_size)
    )
    attach_movie_list_media(movies)
    return movies, total


def _movie_card_page(
    movies: Sequence[Movie], *, page: int, page_size: int, total: int
) -> PageResponse[MovieListItemResource]:
    return PageResponse[MovieListItemResource](
        items=hydrate_movie_cards(movies),
        page=page,
        page_size=page_size,
        total=total,
    )


def list_movie_items(
    filters: MovieListFilter | None = None,
    *,
    sort: str | None = None,
    page: int = 1,
    page_size: int = 20,
    **filter_kwargs,
) -> PageResponse[MovieListItemResource]:
    resolved = MovieListFilter.resolve(filters, filter_kwargs)
    movies, total = _list_movies_page(
        resolved, sort=sort, page=page, page_size=page_size
    )
    return PageResponse[MovieListItemResource](
        items=MovieListItemResource.from_items(movies),
        page=page,
        page_size=page_size,
        total=total,
    )


def list_movies(
    filters: MovieListFilter | None = None,
    *,
    sort: str | None = None,
    query: str | None = None,
    page: int = 1,
    page_size: int = 20,
    **filter_kwargs,
) -> PageResponse[MovieListItemWithRatingResource]:
    resolved = MovieListFilter.resolve(filters, filter_kwargs)
    if query is not None:
        resolved = replace(
            resolved,
            search_terms=split_search_terms(query, error_code="invalid_movie_filter"),
        )
    movies, total = _list_movies_page(
        resolved, sort=sort, page=page, page_size=page_size
    )
    rating_service.attach_movie_scores(movies, include_values=resolved.rated)
    return PageResponse[MovieListItemWithRatingResource](
        items=MovieListItemWithRatingResource.from_items(movies),
        page=page,
        page_size=page_size,
        total=total,
    )


def list_movies_by_series(
    series_id: int,
    sort: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> PageResponse[MovieListItemResource]:
    return list_movie_items(
        MovieListFilter(series_id=series_id), sort=sort, page=page, page_size=page_size
    )


def list_latest_movies(
    page: int = 1, page_size: int = 20
) -> PageResponse[MovieListItemResource]:
    start = max(page - 1, 0) * page_size
    base = (
        Movie.select(Movie.id)
        .join(Media)
        .where(Movie.is_blacklisted == False)
        .group_by(Movie.id)
    )
    total = base.count()
    latest_at = fn.MAX(Media.created_at)
    latest_movies = (
        base.select(Movie.id.alias("movie_id"), latest_at.alias("latest_at"))
        .order_by(latest_at.desc(), Movie.id.desc())
        .offset(start)
        .limit(page_size)
        .alias("latest_movies")
    )
    query, _thin_cover_alias = with_movie_card_relations(
        Movie.select(
            Movie, playable_exists_expression().alias("can_play"), latest_movies.c.latest_at
        ).join(latest_movies, on=(Movie.id == latest_movies.c.movie_id))
    )
    movies = list(query.order_by(latest_movies.c.latest_at.desc(), Movie.id.desc()))
    return _movie_card_page(movies, page=page, page_size=page_size, total=total)


def list_subscribed_actor_latest_movies(
    page: int = 1, page_size: int = 20
) -> PageResponse[MovieListItemResource]:
    start = max(page - 1, 0) * page_size
    subscribed_actor_exists = fn.EXISTS(
        MovieActor.select(MovieActor.id)
        .join(Actor, on=(MovieActor.actor == Actor.id))
        .where(MovieActor.movie == Movie.id, Actor.is_subscribed == True)
    )
    base = Movie.select().where(Movie.is_collection == False, subscribed_actor_exists)
    total = base.count()
    query, _thin_cover_alias = with_movie_card_relations(
        base.select(Movie, playable_exists_expression().alias("can_play"))
    )
    movies = list(
        query.order_by(
            Movie.release_date.is_null(), Movie.release_date.desc(), Movie.id.desc()
        )
        .offset(start)
        .limit(page_size)
    )
    return _movie_card_page(movies, page=page, page_size=page_size, total=total)


def get_interaction_filter_options() -> MovieInteractionFilterOptionsResource:
    """实时计算热度分布，供前端滑块上限使用。"""
    cursor = get_database().execute_sql(
        """
        SELECT COUNT(*) AS movie_count,
          percentile_disc(0.999) WITHIN GROUP (ORDER BY heat) AS heat_p999,
          MAX(heat) AS heat_max
        FROM movie
        WHERE is_blacklisted = FALSE
        """
    )
    movie_count, heat_p999, heat_max = cursor.fetchone() or (0, None, None)
    return MovieInteractionFilterOptionsResource(
        movie_count=int(movie_count or 0),
        heat=MovieInteractionDistributionResource(p999=heat_p999, max=heat_max),
        heat_version=(
            MovieStatsSourceService.describe_bound_source() or {}
        ).get("heat_version"),
    )


def parse_movie_number_query(query: str) -> MovieNumberParseResponse:
    parsed = parse_movie_number_from_text(query.strip())
    return MovieNumberParseResponse(
        query=query,
        parsed=bool(parsed),
        movie_number=parsed or None,
        reason=None if parsed else "movie_number_not_found",
    )


def list_movie_makers(
    *, query: str | None = None, limit: int = 50
) -> list[MovieMakerOptionResource]:
    """按非黑名单影片数倒序检索厂商候选项。"""
    movie_count = fn.COUNT(Movie.id).alias("movie_count")
    maker_query = (
        Movie.select(Movie.maker_name.alias("name"), movie_count)
        .where(
            Movie.is_blacklisted == False,
            Movie.maker_name.is_null(False),
            Movie.maker_name != "",
        )
        .group_by(Movie.maker_name)
    )
    if query is not None:
        maker_query = maker_query.where(Movie.maker_name.contains(query))
    rows = list(
        maker_query.order_by(movie_count.desc(), Movie.maker_name.asc())
        .limit(limit)
        .dicts()
    )
    return [MovieMakerOptionResource.model_validate(row) for row in rows]


def list_movie_series(
    *,
    query: str | None = None,
    series_ids: Sequence[int] | None = None,
    limit: int = 50,
) -> list[MovieSeriesOptionResource]:
    """按非黑名单影片数倒序检索系列候选项，或按指定 ID 批量回显。"""
    movie_count = fn.COUNT(Movie.id).alias("movie_count")
    join_type = JOIN.LEFT_OUTER if series_ids is not None else JOIN.INNER
    series_query = (
        MovieSeries.select(
            MovieSeries.id.alias("series_id"),
            MovieSeries.name,
            movie_count,
        )
        .join(
            Movie,
            join_type,
            on=((Movie.series == MovieSeries.id) & (Movie.is_blacklisted == False)),
        )
        .group_by(MovieSeries.id)
    )
    if series_ids is not None:
        series_query = series_query.where(MovieSeries.id.in_(list(series_ids)))
    if query is not None:
        series_query = series_query.where(MovieSeries.name.contains(query))
    if series_ids is not None:
        series_query = series_query.order_by(MovieSeries.id.asc())
    else:
        series_query = series_query.order_by(
            movie_count.desc(), MovieSeries.name.asc(), MovieSeries.id.asc()
        ).limit(limit)
    rows = list(series_query.dicts())
    return [MovieSeriesOptionResource.model_validate(row) for row in rows]
