"""跨服务共享的 ORM 查询、分页、排序与通用校验辅助函数。"""

from collections.abc import Callable, Sequence
from typing import Any

from peewee import JOIN, IntegrityError, Model, ModelSelect, Ordering, chunked, fn

from src.common.errors import ApiError
from src.common.media_import_status import UNFINISHED_IMPORT_STATUSES
from src.common.movie_numbers import movie_number_lookup_values
from src.common.runtime_time import utc_now_for_db
from src.common.utils import (
    backoff_delay,
    poll_until,
    rest_between_requests,
    safe_int,
    unlink_ignore_missing,
)
from src.i18n import translate
from src.model import DownloadTask, Image, Media, Movie, MovieSeries
from src.model.base import get_database

__all__ = [
    "active_download_task_exists_expression",
    "add_ordered_member",
    "apply_numeric_range_filters",
    "backoff_delay",
    "build_ordered_expressions",
    "count_by_owner",
    "emit_progress",
    "ensure_unique_name",
    "find_movie_by_number",
    "media_exists_expression",
    "paginate",
    "playable_exists_expression",
    "poll_until",
    "remove_ordered_members",
    "replace_ordered_members",
    "require_by_id",
    "require_record",
    "resolve_sort",
    "resolve_sort_expression",
    "rest_between_requests",
    "safe_int",
    "unfinished_import_download_task_exists_expression",
    "unlink_ignore_missing",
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


def validate_page(page: int, page_size: int, *, error_code: str) -> None:
    """校验分页参数。"""
    if page <= 0:
        raise ApiError(422, error_code, "page must be greater than 0", {"page": page})
    if page_size <= 0 or page_size > 100:
        raise ApiError(
            422, error_code, "page_size must be between 1 and 100", {"page_size": page_size}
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


def add_ordered_member(
    link_model: type[Model],
    owner: Model,
    member: Model,
    *,
    owner_field,
    member_field,
) -> None:
    """向有序合集追加单个成员（幂等），并在同一事务内刷新合集 updated_at。"""
    if link_model.get_or_none(owner_field == owner, member_field == member) is not None:
        return
    touched_at = utc_now_for_db()
    try:
        with get_database().atomic():
            next_position = (
                link_model.select(fn.COALESCE(fn.MAX(link_model.position), -1))
                .where(owner_field == owner)
                .scalar()
            ) + 1
            link_model.create(
                **{
                    owner_field.name: owner,
                    member_field.name: member,
                    "position": next_position,
                    "created_at": touched_at,
                    "updated_at": touched_at,
                }
            )
            owner.updated_at = touched_at
            owner.save(only=[type(owner).updated_at])
    except IntegrityError:
        return


def remove_ordered_members(
    link_model: type[Model],
    owner: Model,
    member_ids: Sequence[int],
    *,
    owner_field,
    member_field,
) -> None:
    """从有序合集批量移除成员；不存在的静默跳过，有删除时刷新合集 updated_at。"""
    normalized = list(dict.fromkeys(member_ids))
    if not normalized:
        return
    with get_database().atomic():
        deleted = (
            link_model.delete()
            .where(owner_field == owner, member_field.in_(normalized))
            .execute()
        )
        if deleted:
            owner.updated_at = utc_now_for_db()
            owner.save(only=[type(owner).updated_at])


def replace_ordered_members(
    link_model: type[Model],
    owner: Model,
    member_ids: Sequence[int],
    *,
    owner_field,
    member_field,
    member_model: type[Model],
    require_member: Callable[[int], Any],
) -> None:
    """幂等地把有序合集成员替换为给定有序列表（去重保序，批量校验 + 批量写入）。"""
    ordered_ids = list(dict.fromkeys(member_ids))
    if ordered_ids:
        existing_ids = {
            row[0]
            for row in member_model.select(member_model.id)
            .where(member_model.id.in_(ordered_ids))
            .tuples()
        }
        for member_id in ordered_ids:
            if member_id not in existing_ids:
                require_member(member_id)

    touched_at = utc_now_for_db()
    owner_key = owner_field.name
    member_key = member_field.name
    with get_database().atomic():
        link_model.delete().where(owner_field == owner).execute()
        if ordered_ids:
            rows = [
                {
                    owner_key: owner.id,
                    member_key: member_id,
                    "position": position,
                    "created_at": touched_at,
                    "updated_at": touched_at,
                }
                for position, member_id in enumerate(ordered_ids)
            ]
            for batch in chunked(rows, 500):
                link_model.insert_many(batch).execute()
        owner.updated_at = touched_at
        owner.save(only=[type(owner).updated_at])
