"""影片只读查询、筛选、排序与列表卡片装配。

本模块不依赖 ``collections``、``discovery`` 或 ``transfers``，可被它们无环复用。
"""

from __future__ import annotations

import operator
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from functools import reduce

from peewee import JOIN, SQL, Case, fn

from src.common import parse_movie_number_from_text
from src.common.errors import ApiError
from src.common.han_variants import han_script_variants
from src.common.text_search import split_search_terms
from src.model import (
    Actor,
    Media,
    MediaMediaTag,
    MediaProgress,
    Movie,
    MovieActor,
    MovieRating,
    MovieTag,
    RatingDimension,
    Tag,
    get_database,
)
from src.schema.catalog.movies import (
    MovieCollectionType,
    MovieInteractionDistributionResource,
    MovieInteractionFilterOptionsResource,
    MovieListItemResource,
    MovieListItemWithRatingResource,
    MovieListStatus,
    MovieNumberParseResponse,
    MovieNumberSource,
    MovieWatchProgressResource,
    MovieWatchStatus,
    TagMatchMode,
)
from src.schema.common.pagination import PageResponse
from src.service.catalog.plugin_sources import MovieStatsSourceService
from src.service.catalog.rating_service import RatingService
from src.service.helpers import (
    apply_numeric_range_filters,
    build_ordered_expressions,
    playable_exists_expression,
    resolve_sort_expression,
    with_movie_card_relations,
)

# 已看口径：duration > 0、已看比例 >= 80%（position * 5 >= duration * 4）且距结尾 <= 600 秒。
WATCHED_REMAINING_SECONDS = 600
WATCHED_MIN_RATIO_NUMERATOR = 4
WATCHED_MIN_RATIO_DENOMINATOR = 5
WATCHING_MIN_POSITION_SECONDS = 10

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
    movie_numbers = {
        movie.movie_number
        for movie in movies
        if getattr(movie, "movie_number", None)
    }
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


def attach_movie_list_media(movies: Sequence[Movie]) -> None:
    """为一批影片批量装配媒体摘要、``can_play`` 与观看进度。"""
    from src.service.playback.media_read_service import list_movie_media_summaries

    summaries = list_movie_media_summaries([movie.movie_number for movie in movies])
    for movie in movies:
        movie.media_items = summaries.get(movie.movie_number, [])
        movie.media_count = len(movie.media_items)
        movie.can_play = any(media.valid for media in movie.media_items)
    attach_watch_progress(movies)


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
    """批量入参按大小写不敏感精确 key（strip+upper）去重，不做 '_'/'-' 互换。"""
    ordered_keys: list[str] = []
    display_by_key: dict[str, str] = {}
    for movie_number in movie_numbers:
        key = (movie_number or "").strip().upper()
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
    actor_age_min: int | None = None
    actor_age_max: int | None = None
    tag_ids: list[int] | None = None
    tag_match: TagMatchMode = TagMatchMode.OR
    media_tag_ids: list[int] | None = None
    media_tag_match: TagMatchMode = TagMatchMode.OR
    years: list[int] | None = None
    status: MovieListStatus = MovieListStatus.ALL
    statuses: list[MovieListStatus] | None = None
    status_match: TagMatchMode = TagMatchMode.OR
    watch_status: MovieWatchStatus = MovieWatchStatus.ALL
    watch_statuses: list[MovieWatchStatus] | None = None
    watch_match: TagMatchMode = TagMatchMode.OR
    collection_type: MovieCollectionType = MovieCollectionType.ALL
    series_id: int | None = None
    director_name: str | None = None
    maker_name: str | None = None
    number_source: MovieNumberSource = MovieNumberSource.ALL
    heat_min: int | None = None
    heat_max: int | None = None
    resolution: str | None = None
    resolutions: list[str] | None = None
    blacklisted: bool = False
    rated: bool = False
    search_terms: Sequence[str] = ()

    @classmethod
    def resolve(
        cls, filters: MovieListFilter | None, kwargs: dict
    ) -> MovieListFilter:
        if filters is None:
            return cls(**kwargs)
        return replace(filters, **kwargs) if kwargs else filters


class MovieQueryService:
    """影片列表、筛选、排序与聚合计数查询服务。"""

    FEMALE_GENDER = 1

    MOVIE_LIST_NULLABLE_SORT_FIELDS = {"release_date", "subscribed_at", "my_score"}
    MOVIE_LIST_SORT_FIELD_MAP = {
        "release_date": Movie.release_date,
        "added_at": Movie.id,
        "subscribed_at": Movie.subscribed_at,
        "heat": Movie.heat,
        "my_score": MovieRating.total_score,
    }

    @staticmethod
    def _movie_status_condition(status: MovieListStatus):
        if status == MovieListStatus.SUBSCRIBED:
            return Movie.is_subscribed == True
        if status == MovieListStatus.UNSUBSCRIBED:
            return Movie.is_subscribed == False
        if status == MovieListStatus.PLAYABLE:
            return playable_exists_expression()
        return None

    @staticmethod
    def _combine_conditions(conditions: list, match_mode: TagMatchMode):
        combiner = operator.and_ if match_mode == TagMatchMode.AND else operator.or_
        return reduce(combiner, conditions)

    @classmethod
    def filtered_movies_query(cls, filters: MovieListFilter | None = None, **kwargs):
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

        filtered_query = Movie.select().where(Movie.is_blacklisted == f.blacklisted)
        if f.rated:
            filtered_query = filtered_query.where(
                Movie.id.in_(RatingService.rated_movie_ids())
            )
        if f.actor_id is not None:
            canonical_actor_ids = Actor.select(
                fn.COALESCE(Actor.merged_into, Actor.id)
            ).where(Actor.id == f.actor_id)
            filtered_query = filtered_query.where(
                Movie.id.in_(
                    MovieActor.select(MovieActor.movie).where(
                        MovieActor.actor.in_(canonical_actor_ids)
                    )
                )
            )
        if f.actor_ids is not None:
            canonical_actor_ids = {
                actor.merged_into_id or actor.id
                for actor in Actor.select().where(Actor.id.in_(f.actor_ids))
            }
            actor_movie_ids = MovieActor.select(MovieActor.movie).where(
                MovieActor.actor.in_(canonical_actor_ids)
            )
            if f.actor_match == TagMatchMode.AND:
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
                    Actor.gender == cls.FEMALE_GENDER,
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

        status_values = (
            f.statuses
            if f.statuses is not None
            else ([f.status] if f.status != MovieListStatus.ALL else [])
        )
        status_conditions = [
            condition
            for condition in (cls._movie_status_condition(value) for value in status_values)
            if condition is not None
        ]
        if status_conditions:
            filtered_query = filtered_query.where(
                cls._combine_conditions(status_conditions, f.status_match)
            )

        watch_status_values = (
            f.watch_statuses
            if f.watch_statuses is not None
            else ([f.watch_status] if f.watch_status != MovieWatchStatus.ALL else [])
        )
        watch_conditions = [
            condition
            for condition in (
                watch_status_expression(value) for value in watch_status_values
            )
            if condition is not None
        ]
        if watch_conditions:
            filtered_query = filtered_query.where(
                cls._combine_conditions(watch_conditions, f.watch_match)
            )

        if f.collection_type == MovieCollectionType.SINGLE:
            filtered_query = filtered_query.where(Movie.is_collection == False)
        if f.series_id is not None:
            filtered_query = filtered_query.where(Movie.series == f.series_id)
        if f.director_name is not None:
            filtered_query = filtered_query.where(Movie.director_name == f.director_name)
        if f.maker_name is not None:
            filtered_query = filtered_query.where(Movie.maker_name == f.maker_name)
        if f.number_source == MovieNumberSource.FC2:
            filtered_query = filtered_query.where(Movie.movie_number.startswith("FC2"))
        elif f.number_source == MovieNumberSource.REGULAR:
            filtered_query = filtered_query.where(~(Movie.movie_number.startswith("FC2")))

        filtered_query = apply_numeric_range_filters(
            filtered_query,
            (("heat", Movie.heat, f.heat_min, f.heat_max),),
            error_code="invalid_movie_filter",
        )
        if f.resolutions:
            filtered_query = filtered_query.where(
                reduce(
                    operator.or_,
                    (
                        resolution_exists_expression(
                            value, error_code="invalid_movie_filter"
                        )
                        for value in f.resolutions
                    ),
                )
            )
        elif f.resolution is not None:
            filtered_query = filtered_query.where(
                resolution_exists_expression(
                    f.resolution, error_code="invalid_movie_filter"
                )
            )
        if f.search_terms:
            filtered_query = filtered_query.where(cls._search_conditions(f.search_terms))
        return filtered_query

    @staticmethod
    def _number_search_target(term: str):
        normalized = term.strip().upper()
        if not any(char.isascii() and char.isalnum() for char in normalized):
            return None, ""
        if re.fullmatch(r"\d+[-_]\d+", normalized):
            return Movie.movie_number, normalized
        key = normalized.replace("-", "").replace("_", "")
        if key.startswith("FC2PPV"):
            key = "FC2" + key[len("FC2PPV") :]
        expression = fn.REPLACE(
            fn.UPPER(fn.TRANSLATE(Movie.movie_number, "-_", "")), "FC2PPV", "FC2"
        )
        return expression, key

    @classmethod
    def _search_term_conditions(cls, term: str) -> list:
        conditions = [Movie.title.contains(term)]
        number_expression, number_key = cls._number_search_target(term)
        if number_expression is not None:
            conditions.append(number_expression.contains(number_key))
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

    @classmethod
    def _search_conditions(cls, search_terms: Sequence[str]):
        return reduce(
            operator.and_,
            (
                reduce(operator.or_, cls._search_term_conditions(term))
                for term in search_terms
            ),
        )

    @classmethod
    def _search_score_expression(cls, search_terms: Sequence[str]):
        term_scores = []
        for term in search_terms:
            conditions: list[tuple] = []
            number_expression, number_key = cls._number_search_target(term)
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

    @classmethod
    def _build_movie_search_sort(cls, search_terms: Sequence[str]) -> list:
        return [
            cls._search_score_expression(search_terms),
            *build_ordered_expressions(
                Movie.release_date, "desc", nullable=True, tie_breaker=Movie.id
            ),
        ]

    @staticmethod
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
            RatingService.dimension_score_expression(dimension_id),
            direction,
            nullable=True,
            tie_breaker=Movie.id,
        )

    @staticmethod
    def needs_rating_join(sort: str | None) -> bool:
        normalized = (sort or "").strip().lower()
        return normalized.startswith(("my_score:", "dimension_"))

    @classmethod
    def build_movie_list_sort(
        cls,
        sort: str | None,
        status: MovieListStatus = MovieListStatus.ALL,
        *,
        error_code: str = "invalid_movie_filter",
        allow_added_at: bool | None = None,
        extra_sort_builders: dict | None = None,
        default: Sequence | None = (Movie.movie_number.asc(),),
    ) -> Sequence | None:
        """解析 ``field:direction``（含 ``dimension_<id>:direction``）排序表达式。"""
        dimension_sort = cls._parse_rating_dimension_sort(sort, error_code=error_code)
        if dimension_sort is not None:
            return dimension_sort

        def _added_at_order(_field_name: str, direction: str) -> list:
            latest_media = Media.select(fn.MAX(Media.created_at)).where(
                Media.movie == Movie.movie_number
            )
            return build_ordered_expressions(
                latest_media, direction, tie_breaker=Movie.id
            )

        builders: dict = {}
        if status == MovieListStatus.PLAYABLE if allow_added_at is None else allow_added_at:
            builders["added_at"] = _added_at_order
        if extra_sort_builders:
            builders.update(extra_sort_builders)

        field_map = dict(cls.MOVIE_LIST_SORT_FIELD_MAP)
        for key in builders:
            field_map.setdefault(key, Movie.id)

        return resolve_sort_expression(
            sort,
            field_map,
            error_code=error_code,
            nullable_fields=cls.MOVIE_LIST_NULLABLE_SORT_FIELDS,
            tie_breaker=Movie.id,
            default=list(default) if default is not None else None,
            extra_sort_builders=builders or None,
        )

    @classmethod
    def movie_list_query(
        cls,
        filters: MovieListFilter | None = None,
        *,
        sort: str | None = None,
        **filter_kwargs,
    ):
        """补齐卡片关联、``can_play`` 与排序表达式的列表查询。"""
        f = MovieListFilter.resolve(filters, filter_kwargs)
        can_play_expression = playable_exists_expression().alias("can_play")
        query, _thin_cover_alias = with_movie_card_relations(
            cls.filtered_movies_query(f).select(Movie, can_play_expression)
        )
        if cls.needs_rating_join(sort):
            query = query.switch(Movie).join(
                MovieRating, JOIN.LEFT_OUTER, on=(MovieRating.movie == Movie.id)
            )
        if f.search_terms and (sort is None or not sort.strip()):
            order_by = cls._build_movie_search_sort(f.search_terms)
        else:
            sort_status = f.status
            if f.statuses:
                sort_status = (
                    MovieListStatus.PLAYABLE
                    if MovieListStatus.PLAYABLE in f.statuses
                    else (
                        f.statuses[0]
                        if len(f.statuses) == 1
                        else MovieListStatus.ALL
                    )
                )
            order_by = cls.build_movie_list_sort(sort, sort_status)
        return query.order_by(*order_by)

    @classmethod
    def count_movies(cls, filters: MovieListFilter | None = None, **filter_kwargs) -> int:
        return cls.filtered_movies_query(filters, **filter_kwargs).count()

    @classmethod
    def _list_movies_page(
        cls,
        filters: MovieListFilter,
        *,
        sort: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[Movie], int]:
        start = max(page - 1, 0) * page_size
        total = cls.count_movies(filters)
        movies = list(
            cls.movie_list_query(filters, sort=sort).offset(start).limit(page_size)
        )
        attach_movie_list_media(movies)
        return movies, total

    @classmethod
    def list_movie_items(
        cls,
        filters: MovieListFilter | None = None,
        *,
        sort: str | None = None,
        page: int = 1,
        page_size: int = 20,
        **filter_kwargs,
    ) -> PageResponse[MovieListItemResource]:
        resolved = MovieListFilter.resolve(filters, filter_kwargs)
        movies, total = cls._list_movies_page(
            resolved, sort=sort, page=page, page_size=page_size
        )
        return PageResponse[MovieListItemResource](
            items=MovieListItemResource.from_items(movies),
            page=page,
            page_size=page_size,
            total=total,
        )

    @classmethod
    def list_movies(
        cls,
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
        movies, total = cls._list_movies_page(
            resolved, sort=sort, page=page, page_size=page_size
        )
        RatingService.attach_movie_scores(movies, include_values=resolved.rated)
        return PageResponse[MovieListItemWithRatingResource](
            items=MovieListItemWithRatingResource.from_items(movies),
            page=page,
            page_size=page_size,
            total=total,
        )

    @classmethod
    def list_movies_by_series(
        cls,
        series_id: int,
        sort: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> PageResponse[MovieListItemResource]:
        return cls.list_movie_items(
            MovieListFilter(series_id=series_id),
            sort=sort,
            page=page,
            page_size=page_size,
        )

    @classmethod
    def list_latest_movies(
        cls, page: int = 1, page_size: int = 20
    ) -> PageResponse[MovieListItemResource]:
        start = max(page - 1, 0) * page_size
        total = (
            Movie.select(Movie.id)
            .join(Media)
            .where(Movie.is_blacklisted == False)
            .group_by(Movie.id)
            .count()
        )
        can_play_expression = playable_exists_expression().alias("can_play")
        latest_media_created_at = fn.MAX(Media.created_at)
        latest_movies = (
            Movie.select(
                Movie.id.alias("movie_id"),
                latest_media_created_at.alias("latest_at"),
            )
            .join(Media)
            .where(Movie.is_blacklisted == False)
            .group_by(Movie.id)
            .order_by(latest_media_created_at.desc(), Movie.id.desc())
            .offset(start)
            .limit(page_size)
            .alias("latest_movies")
        )
        query, _thin_cover_alias = with_movie_card_relations(
            Movie.select(Movie, can_play_expression, latest_movies.c.latest_at).join(
                latest_movies, on=(Movie.id == latest_movies.c.movie_id)
            )
        )
        movies = list(query.order_by(latest_movies.c.latest_at.desc(), Movie.id.desc()))
        return PageResponse[MovieListItemResource](
            items=hydrate_movie_cards(movies),
            page=page,
            page_size=page_size,
            total=total,
        )

    @classmethod
    def list_subscribed_actor_latest_movies(
        cls, page: int = 1, page_size: int = 20
    ) -> PageResponse[MovieListItemResource]:
        start = max(page - 1, 0) * page_size
        total = (
            Movie.select(Movie.id)
            .join(MovieActor, JOIN.INNER, on=(MovieActor.movie == Movie.id))
            .join(Actor, JOIN.INNER, on=(MovieActor.actor == Actor.id))
            .where(Actor.is_subscribed == True, Movie.is_collection == False)
            .distinct()
            .count()
        )
        can_play_expression = playable_exists_expression().alias("can_play")
        subscribed_actor_exists = fn.EXISTS(
            MovieActor.select(MovieActor.id)
            .join(Actor, on=(MovieActor.actor == Actor.id))
            .where(MovieActor.movie == Movie.id, Actor.is_subscribed == True)
        )
        latest_movies = (
            Movie.select(
                Movie.id.alias("movie_id"),
                Movie.release_date.alias("release_date"),
            )
            .where(Movie.is_collection == False, subscribed_actor_exists)
            .order_by(
                Movie.release_date.is_null(), Movie.release_date.desc(), Movie.id.desc()
            )
            .offset(start)
            .limit(page_size)
            .alias("latest_subscribed_actor_movies")
        )
        query, _thin_cover_alias = with_movie_card_relations(
            Movie.select(
                Movie, can_play_expression, latest_movies.c.release_date
            ).join(latest_movies, on=(Movie.id == latest_movies.c.movie_id))
        )
        movies = list(
            query.order_by(
                latest_movies.c.release_date.is_null(),
                latest_movies.c.release_date.desc(),
                Movie.id.desc(),
            )
        )
        return PageResponse[MovieListItemResource](
            items=hydrate_movie_cards(movies),
            page=page,
            page_size=page_size,
            total=total,
        )

    @staticmethod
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
        row = cursor.fetchone() or (0, None, None)
        movie_count, heat_p999, heat_max = row
        return MovieInteractionFilterOptionsResource(
            movie_count=int(movie_count or 0),
            heat=MovieInteractionDistributionResource(p999=heat_p999, max=heat_max),
            heat_version=(
                MovieStatsSourceService.describe_bound_source() or {}
            ).get("heat_version"),
        )

    @staticmethod
    def parse_movie_number_query(query: str) -> MovieNumberParseResponse:
        parsed_movie_number = parse_movie_number_from_text(query.strip())
        if not parsed_movie_number:
            return MovieNumberParseResponse(
                query=query,
                parsed=False,
                movie_number=None,
                reason="movie_number_not_found",
            )
        return MovieNumberParseResponse(
            query=query,
            parsed=True,
            movie_number=parsed_movie_number,
            reason=None,
        )
