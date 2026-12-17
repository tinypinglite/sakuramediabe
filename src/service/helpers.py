"""跨服务共享的 ORM 查询、分页、排序与通用校验辅助函数。"""

import re
from collections.abc import Callable, Iterable, Sequence
from typing import Any

from peewee import JOIN, SQL, Case, Model, ModelSelect, Ordering, fn

from src.common.errors import ApiError
from src.common.media_import_status import UNFINISHED_IMPORT_STATUSES
from src.common.movie_numbers import (
    expand_movie_number_lookup_values,
    movie_number_lookup_values,
    normalize_movie_number,
)
from src.common.utils import backoff_delay, safe_int
from src.i18n import translate
from src.model import DownloadTask, Image, Media, MediaThumbnail, Movie, MovieSeries

__all__ = [
    "active_download_task_exists_expression",
    "apply_numeric_range_filters",
    "backoff_delay",
    "build_ordered_expressions",
    "count_by_owner",
    "download_task_matches_movie_expression",
    "emit_progress",
    "ensure_unique_name",
    "find_movie_by_number",
    "load_movies_by_numbers",
    "load_valid_thumbnails_by_ids",
    "media_exists_expression",
    "movie_number_in_expression",
    "movie_number_search_target",
    "normalized_number_contains",
    "paginate",
    "playable_exists_expression",
    "require_by_id",
    "require_movie_by_number",
    "require_record",
    "resolve_sort",
    "resolve_sort_expression",
    "safe_int",
    "sql_movie_number_matches_expression",
    "sql_normalized_movie_number",
    "unfinished_import_download_task_exists_expression",
    "valid_thumbnail_query",
    "validate_page",
    "with_movie_card_relations",
]

_SQL_PURE_NUMERIC_REGEX = r"^[0-9]+[-_][0-9]+$"
_SQL_FC2_LOOKUP_REGEX = r"^FC2(?:[-_.]?PPV)?[-_.]?([0-9]{1,9})$"
_SQL_TRIM_WHITESPACE = " \t\n\r\f\v\u3000"


def count_by_owner(
    link_model: type[Model],
    owner_fk,
    owner_ids: Sequence,
    *extra_filters,
) -> dict[int, int]:
    """按 owner 外键批量统计关联条数，返回 {owner_id: count}。"""
    if not owner_ids:
        return {}
    query = (
        link_model.select(owner_fk, fn.COUNT(link_model.id))
        .where(owner_fk.in_(owner_ids))
        .group_by(owner_fk)
    )
    if extra_filters:
        query = query.where(*extra_filters)
    return {row[0]: int(row[1]) for row in query.tuples()}


def require_record(
    model_class: type[Model],
    *conditions,
    error_code: str,
    error_message: str,
    error_details: dict | None = None,
    status_code: int = 404,
    query: ModelSelect | None = None,
):
    """从数据库查询单条记录，不存在则抛出 ApiError。"""
    if query is not None:
        record = query.where(*conditions).get_or_none()
    else:
        record = model_class.get_or_none(*conditions)
    if record is None:
        raise ApiError(status_code, error_code, error_message, error_details)
    return record


def require_by_id(
    model_class: type[Model],
    entity_id: int,
    entity_name: str,
    *,
    error_code: str | None = None,
    error_message: str | None = None,
    error_details_key: str | None = None,
    query: ModelSelect | None = None,
):
    """按主键查找单条记录，不存在抛 ApiError(404)。"""
    details_key = error_details_key or f"{entity_name}_id"
    return require_record(
        model_class,
        model_class.id == entity_id,
        error_code=error_code or f"{entity_name}_not_found",
        error_message=error_message or f"{entity_name} not found",
        error_details={details_key: entity_id},
        query=query,
    )


def validate_page(
    page: int, page_size: int, *, error_code: str, max_page_size: int = 100
) -> None:
    """校验分页参数。"""
    if page <= 0:
        raise ApiError(422, error_code, "page must be greater than 0", {"page": page})
    if page_size <= 0 or page_size > max_page_size:
        raise ApiError(
            422,
            error_code,
            f"page_size must be between 1 and {max_page_size}",
            {"page_size": page_size},
        )


def paginate(
    query: ModelSelect,
    page: int,
    page_size: int,
    *,
    error_code: str,
    item_mapper=None,
    response_model,
):
    """执行分页查询并组装 PageResponse；内部无条件校验分页参数。"""
    validate_page(page, page_size, error_code=error_code)
    total = query.count()
    start = (page - 1) * page_size
    rows = list(query.offset(start).limit(page_size))
    items = rows if item_mapper is None else [item_mapper(row) for row in rows]
    return response_model(items=items, page=page, page_size=page_size, total=total)


def emit_progress(callback, **payload) -> None:
    """向进度回调发射事件；回调为空时静默跳过。"""
    if callback is None:
        return
    text_key = payload.pop("text_key", None)
    text_params = payload.pop("text_params", None)
    if text_key and not payload.get("text"):
        payload["text"] = translate(text_key, **(text_params or {}))
    callback(payload)


def resolve_sort(
    value: str | None,
    allowed_sorts: dict[str, Sequence],
    *,
    default_key: str,
    error_code: str,
) -> Sequence:
    """通过 dict-lookup 解析排序表达式，无效值抛 ApiError(422)。"""
    if value is None:
        return allowed_sorts[default_key]
    normalized = value.strip().lower()
    if not normalized:
        return allowed_sorts[default_key]
    if normalized not in allowed_sorts:
        raise ApiError(422, error_code, "Invalid sort expression", {"sort": value})
    return allowed_sorts[normalized]


def build_ordered_expressions(
    sort_field,
    direction: str,
    *,
    nullable: bool = False,
    tie_breaker=None,
    extra: Sequence = (),
) -> list:
    """把排序列 + 方向组装成 order_by 表达式列表。"""
    direction = direction.upper()
    ordered_field = Ordering(sort_field, direction, nulls="last" if nullable else None)
    tie = (
        []
        if tie_breaker is None
        else [Ordering(tie_breaker, direction, nulls="last" if nullable else None)]
    )
    return [ordered_field, *extra, *tie]


def resolve_sort_expression(
    value: str | None,
    field_map: dict[str, Any],
    *,
    error_code: str,
    nullable_fields: set[str] = frozenset(),
    tie_breaker=None,
    default: Sequence | None = None,
    extra_sort_builders: dict[str, Callable[[str, str], list]] | None = None,
) -> Sequence | None:
    """解析 ``field:direction`` 排序表达式并补稳定次级排序；无效值抛 ApiError(422)。"""
    if value is None or not value.strip():
        return default
    normalized = value.strip().lower()
    try:
        field_name, direction = normalized.split(":", 1)
    except ValueError as exc:
        raise ApiError(422, error_code, "Invalid sort expression", {"sort": value}) from exc
    if field_name not in field_map or direction not in ("asc", "desc"):
        raise ApiError(422, error_code, "Invalid sort expression", {"sort": value})
    if extra_sort_builders and field_name in extra_sort_builders:
        return extra_sort_builders[field_name](field_name, direction)
    return build_ordered_expressions(
        field_map[field_name],
        direction,
        nullable=field_name in nullable_fields,
        tie_breaker=tie_breaker,
    )


def apply_numeric_range_filters(
    query,
    ranges: Sequence[tuple[str, Any, int | float | None, int | float | None]],
    *,
    error_code: str,
):
    """按 ``(字段名, 列, 下限, 上限)`` 依次应用数值范围条件。"""
    for name, field, minimum, maximum in ranges:
        if minimum is not None and maximum is not None and minimum > maximum:
            raise ApiError(
                422,
                error_code,
                f"{name}_min 不能大于 {name}_max",
                {f"{name}_min": minimum, f"{name}_max": maximum},
            )
        if minimum is not None:
            query = query.where(field >= minimum)
        if maximum is not None:
            query = query.where(field <= maximum)
    return query


def playable_exists_expression():
    """返回"影片是否存在可播放媒体"的子查询表达式。"""
    playable_media = Media.select(Media.id).where(
        Media.valid == True,
        Media.movie == Movie.movie_number,
    )
    return fn.EXISTS(playable_media)


def media_exists_expression():
    """返回"影片是否存在任何 media 行"的子查询表达式（不区分 valid）。"""
    media_query = Media.select(Media.id).where(Media.movie == Movie.movie_number)
    return fn.EXISTS(media_query)


def sql_normalized_movie_number(column):
    """与 Python ``normalize_movie_number`` 等价的 PostgreSQL 表达式（零改表跨表匹配）。"""
    compact = fn.REPLACE(
        fn.UPPER(fn.BTRIM(fn.COALESCE(column, ""), _SQL_TRIM_WHITESPACE)), " ", ""
    )
    return Case(
        None,
        (
            (compact.regexp(_SQL_PURE_NUMERIC_REGEX), compact),
            (
                compact.regexp(_SQL_FC2_LOOKUP_REGEX),
                fn.REGEXP_REPLACE(compact, _SQL_FC2_LOOKUP_REGEX, r"FC2-\1"),
            ),
        ),
        fn.REPLACE(fn.REPLACE(compact, "_", "-"), "PPV-", ""),
    )


def sql_movie_number_matches_expression(column_a, column_b):
    """跨表番号等值匹配表达式（兼容 FC2-PPV / 大小写 / -_，排除 NULL 与空串）。"""
    norm_a = sql_normalized_movie_number(column_a)
    norm_b = sql_normalized_movie_number(column_b)
    return (
        column_a.is_null(False)
        & column_b.is_null(False)
        & (norm_a != "")
        & (norm_a == norm_b)
    )


def download_task_matches_movie_expression():
    """索引友好的 DownloadTask.movie <-> Movie.movie_number 匹配条件。

    仅对外层 Movie.movie_number 计算等值候选，内层 DownloadTask.movie 保持裸列 IN 比较，
    使 PostgreSQL 在相关 EXISTS 子查询中直接走 download_task_movie_number 索引，同时天然排除 NULL。
    """
    normalized_movie = sql_normalized_movie_number(Movie.movie_number)
    fc2_ppv_alias = Case(
        None,
        (
            (
                normalized_movie.regexp(r"^FC2-[0-9]{1,9}$"),
                fn.CONCAT("FC2-PPV-", fn.SUBSTRING(normalized_movie, 5)),
            ),
        ),
        normalized_movie,
    )
    return (
        DownloadTask.movie.is_null(False)
        & (normalized_movie != "")
        & DownloadTask.movie.in_(
            [Movie.movie_number, normalized_movie, fc2_ppv_alias]
        )
    )


def movie_number_in_expression(column, values: Iterable[str | None]):
    """按番号等值候选集构造 UPPER(column) IN (...) 条件，空输入返回恒假条件。"""
    candidates = expand_movie_number_lookup_values(values)
    if not candidates:
        return SQL("FALSE")
    return fn.UPPER(column).in_(tuple(candidates))


def movie_number_search_target(column, term: str):
    """返回番号子串匹配用的 (SQL 表达式, 归一化词)；词不含 ASCII 字母数字时返回 (None, '')。"""
    normalized = (term or "").strip().upper()
    if not any(char.isascii() and char.isalnum() for char in normalized):
        return None, ""
    if re.fullmatch(r"\d+\s*[-_]\s*\d+", normalized):
        return column, re.sub(r"\s+", "", normalized)
    key = normalized.replace("-", "").replace("_", "").replace(" ", "")
    if key.startswith("FC2PPV"):
        key = "FC2" + key[len("FC2PPV") :]
    expression = fn.REPLACE(
        fn.UPPER(fn.TRANSLATE(column, "-_ ", "")), "FC2PPV", "FC2"
    )
    return expression, key


def normalized_number_contains(column, term: str):
    """番号列的子串匹配表达式；词里没有任何 ASCII 字母数字时返回 None。"""
    expression, key = movie_number_search_target(column, term)
    if expression is None:
        return None
    normalized = (term or "").strip().upper()
    if expression is column:
        return column.contains(key)
    return expression.contains(key) | column.contains(normalized)


def active_download_task_exists_expression():
    """返回"影片是否存在活跃下载任务"的子查询表达式。"""
    active_tasks = DownloadTask.select(DownloadTask.id).where(
        download_task_matches_movie_expression()
        & DownloadTask.state.in_(("queued", "downloading", "completed"))
    )
    return fn.EXISTS(active_tasks)


def unfinished_import_download_task_exists_expression():
    """返回"影片是否存在导入仍在途的活跃下载任务"的子查询表达式。"""
    tasks = DownloadTask.select(DownloadTask.id).where(
        download_task_matches_movie_expression()
        & DownloadTask.state.in_(("queued", "downloading", "completed"))
        & DownloadTask.import_status.in_(UNFINISHED_IMPORT_STATUSES)
    )
    return fn.EXISTS(tasks)


def find_movie_by_number(value: str, *, query: ModelSelect | None = None):
    """人工输入定位影片：单次 UPPER IN 索引查询，并按候选优先序返回首条命中。"""
    candidates = movie_number_lookup_values(value)
    if not candidates:
        return None
    base_query = query if query is not None else Movie.select()
    rows = list(
        base_query.where(fn.UPPER(Movie.movie_number).in_(tuple(candidates))).order_by(
            Movie.id.asc()
        )
    )
    if not rows:
        return None
    if len(rows) == 1:
        return rows[0]
    rank = {candidate: idx for idx, candidate in enumerate(candidates)}
    rows.sort(
        key=lambda movie: (
            rank.get((movie.movie_number or "").strip().upper(), len(candidates)),
            movie.id,
        )
    )
    return rows[0]


def require_movie_by_number(
    value: str,
    *,
    query: ModelSelect | None = None,
    error_message: str = "影片不存在",
) -> Movie:
    """按等值番号候选定位影片，不存在则抛出 ApiError(404)。"""
    movie = find_movie_by_number(value, query=query)
    if movie is None:
        raise ApiError(
            404,
            "movie_not_found",
            error_message,
            {"movie_number": value},
        )
    return movie


def load_movies_by_numbers(
    values: Iterable[str | None],
    *,
    with_card_relations: bool = False,
    fields: Sequence | None = None,
) -> dict[str, Movie]:
    """按番号批量加载影片，返回以 normalize_movie_number 为键的映射。"""
    candidates = expand_movie_number_lookup_values(values)
    if not candidates:
        return {}
    if with_card_relations:
        query, _thin_cover_alias = with_movie_card_relations(Movie.select(Movie))
    elif fields is not None:
        query = Movie.select(*fields)
    else:
        query = Movie.select()
    movies: dict[str, Movie] = {}
    for movie in (
        query.where(fn.UPPER(Movie.movie_number).in_(tuple(candidates)))
        .order_by(Movie.id.asc())
    ):
        key = normalize_movie_number(movie.movie_number) or movie.movie_number
        movies.setdefault(key, movie)
    return movies


def with_movie_card_relations(query):
    """给影片卡片查询追加封面、竖封面和系列关联。"""
    thin_cover_alias = Image.alias()
    query = (
        query.select_extend(Image, thin_cover_alias, MovieSeries)
        .join(Image, JOIN.LEFT_OUTER, on=(Movie.cover_image == Image.id))
        .switch(Movie)
        .join(
            thin_cover_alias,
            JOIN.LEFT_OUTER,
            on=(Movie.thin_cover_image == thin_cover_alias.id),
            attr="thin_cover_image",
        )
        .switch(Movie)
        .join(MovieSeries, JOIN.LEFT_OUTER, on=(Movie.series == MovieSeries.id))
    )
    return query, thin_cover_alias


def ensure_unique_name(
    model_class: type[Model],
    name: str,
    *,
    exclude_id: int | None = None,
    error_code: str,
    error_message: str,
) -> None:
    """校验 ``model_class.name`` 唯一；更新时排除 ``exclude_id``，冲突抛 ApiError(409)。"""
    query = model_class.select(model_class.id).where(model_class.name == name)
    if exclude_id is not None:
        query = query.where(model_class.id != exclude_id)
    if query.exists():
        raise ApiError(409, error_code, error_message, {"name": name})


def valid_thumbnail_query():
    """返回预载 Image / Media / Movie 且过滤黑名单与失效媒体的缩略图查询。"""
    return (
        MediaThumbnail.select(MediaThumbnail, Image, Media, Movie)
        .join(Image)
        .switch(MediaThumbnail)
        .join(Media)
        .join(Movie, JOIN.INNER, on=(Media.movie == Movie.movie_number))
        .where(Media.valid == True, Movie.is_blacklisted == False)
    )


def load_valid_thumbnails_by_ids(
    thumbnail_ids: Sequence[int],
) -> dict[int, MediaThumbnail]:
    """按 ID 批量加载有效媒体且未拉黑影片的缩略图（预载 Image / Media / Movie）。"""
    if not thumbnail_ids:
        return {}
    unique_ids = [int(item) for item in dict.fromkeys(thumbnail_ids)]
    rows = valid_thumbnail_query().where(MediaThumbnail.id.in_(unique_ids))
    return {int(row.id): row for row in rows}

