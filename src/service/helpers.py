"""跨服务共享的 ORM 查询、分页、排序与通用校验辅助函数。"""

from collections.abc import Callable, Sequence
from typing import Any

from peewee import JOIN, Model, ModelSelect, Ordering, fn

from src.common.errors import ApiError
from src.common.media_import_status import UNFINISHED_IMPORT_STATUSES
from src.common.movie_numbers import movie_number_lookup_values
from src.common.utils import backoff_delay, safe_int
from src.i18n import translate
from src.model import DownloadTask, Image, Media, MediaThumbnail, Movie, MovieSeries

__all__ = [
    "active_download_task_exists_expression",
    "apply_numeric_range_filters",
    "backoff_delay",
    "build_ordered_expressions",
    "count_by_owner",
    "emit_progress",
    "ensure_unique_name",
    "find_movie_by_number",
    "load_valid_thumbnails_by_ids",
    "media_exists_expression",
    "paginate",
    "playable_exists_expression",
    "require_by_id",
    "require_record",
    "resolve_sort",
    "resolve_sort_expression",
    "safe_int",
    "unfinished_import_download_task_exists_expression",
    "valid_thumbnail_query",
    "validate_page",
    "with_movie_card_relations",
]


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


def active_download_task_exists_expression():
    """返回"影片是否存在活跃下载任务"的子查询表达式。"""
    active_tasks = DownloadTask.select(DownloadTask.id).where(
        (DownloadTask.movie == Movie.movie_number)
        & DownloadTask.state.in_(("queued", "downloading", "completed"))
    )
    return fn.EXISTS(active_tasks)


def unfinished_import_download_task_exists_expression():
    """返回"影片是否存在导入仍在途的活跃下载任务"的子查询表达式。"""
    tasks = DownloadTask.select(DownloadTask.id).where(
        (DownloadTask.movie == Movie.movie_number)
        & DownloadTask.state.in_(("queued", "downloading", "completed"))
        & DownloadTask.import_status.in_(UNFINISHED_IMPORT_STATUSES)
    )
    return fn.EXISTS(tasks)


def find_movie_by_number(value: str):
    """人工输入定位影片：逐个候选做大小写不敏感的等值点查，命中即返回。"""
    for candidate in movie_number_lookup_values(value):
        movie = Movie.get_or_none(fn.UPPER(Movie.movie_number) == candidate)
        if movie is not None:
            return movie
    return None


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

