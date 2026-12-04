"""标签查询、规范化映射与批量合并任务。"""

from __future__ import annotations

import csv
import unicodedata
from functools import lru_cache
from pathlib import Path

from peewee import JOIN, IntegrityError, fn

from src.common.errors import ApiError
from src.i18n import translate
from src.i18n.locale import current_language, normalize_language
from src.model import MovieTag, Tag, get_database
from src.schema.catalog.movies import (
    MovieCollectionType,
    MovieListItemResource,
    MovieListStatus,
    TagListItemResource,
)
from src.schema.common.pagination import PageResponse
from src.service.catalog import movie_query_service
from src.service.catalog.movie_query_service import MovieListFilter
from src.service.helpers import (
    build_ordered_expressions,
    resolve_sort_expression,
)

TAG_NAME_NORMALIZE_TASK_KEY = "tag_name_normalize"
_DATA_PATH = Path(__file__).with_name("data") / "tag_names.csv"
_TARGET_COLUMNS = {"zh-CN": "zh_cn", "en": "en"}
_SOURCE_COLUMNS = ("zh_cn", "zh_tw", "en")


def _normalize_tag_key(value: str | None) -> str:
    return unicodedata.normalize("NFKC", value or "").strip().casefold()


@lru_cache(maxsize=1)
def _load_tag_name_rows() -> tuple[dict[str, str], ...]:
    with _DATA_PATH.open(encoding="utf-8", newline="") as handle:
        return tuple(csv.DictReader(handle))


@lru_cache(maxsize=2)
def _build_tag_lookup(target_language: str) -> dict[str, str]:
    target_column = _TARGET_COLUMNS[target_language]
    lookup: dict[str, str] = {}
    ambiguous: set[str] = set()
    for row in _load_tag_name_rows():
        target_name = (row.get(target_column) or "").strip()
        if not target_name:
            continue
        for source_column in _SOURCE_COLUMNS:
            source_name = _normalize_tag_key(row.get(source_column))
            if not source_name:
                continue
            existing = lookup.get(source_name)
            if existing is None:
                lookup[source_name] = target_name
            elif existing != target_name:
                ambiguous.add(source_name)
    for source_name in ambiguous:
        lookup.pop(source_name, None)
    return lookup


def resolve_tag_name(name: str, language: str | None = None) -> str:
    target_language = normalize_language(language) or current_language()
    target_language = normalize_language(target_language) or "zh-CN"
    return _build_tag_lookup(target_language).get(_normalize_tag_key(name), name)


def _normalize_query(query: str | None) -> str | None:
    if query is None:
        return None
    normalized = query.strip()
    if not normalized:
        raise ApiError(
            422, "invalid_tag_filter", "Invalid tag filter", {"query": query}
        )
    return normalized


def _build_tag_sort(sort: str | None):
    def _movie_count_order(_field_name: str, direction: str) -> list:
        return build_ordered_expressions(
            fn.COUNT(MovieTag.movie),
            direction,
            tie_breaker=Tag.id,
            extra=(Tag.name.asc(),),
        )

    normalized_sort = (sort or "").strip() or "movie_count:desc"
    return resolve_sort_expression(
        normalized_sort,
        {"movie_count": fn.COUNT(MovieTag.movie), "name": Tag.name},
        error_code="invalid_tag_filter",
        tie_breaker=Tag.id,
        extra_sort_builders={"movie_count": _movie_count_order},
    )


def _tag_count_query(query: str | None = None):
    movie_count = fn.COUNT(MovieTag.movie).alias("movie_count")
    tag_query = (
        Tag.select(Tag, movie_count)
        .join(MovieTag, JOIN.LEFT_OUTER)
        .group_by(Tag.id)
    )
    normalized_query = _normalize_query(query)
    if normalized_query is not None:
        tag_query = tag_query.where(Tag.name.contains(normalized_query))
    return tag_query


def list_tags(
    query: str | None = None, sort: str | None = None
) -> list[TagListItemResource]:
    tags = list(_tag_count_query(query).order_by(*_build_tag_sort(sort)))
    return TagListItemResource.from_items(tags)


def get_tag(tag_id: int) -> TagListItemResource:
    tag = _tag_count_query().where(Tag.id == tag_id).first()
    if tag is None:
        raise ApiError(404, "tag_not_found", "Tag not found", {"tag_id": tag_id})
    return TagListItemResource.from_attributes_model(tag)


def list_tag_movies(
    tag_id: int,
    years: list[int] | None = None,
    status: MovieListStatus = MovieListStatus.ALL,
    collection_type: MovieCollectionType = MovieCollectionType.ALL,
    sort: str | None = None,
    director_name: str | None = None,
    maker_name: str | None = None,
    heat_min: int | None = None,
    heat_max: int | None = None,
    cover_appeal_min: float | None = None,
    cover_appeal_max: float | None = None,
    media_appeal_min: float | None = None,
    media_appeal_max: float | None = None,
    page: int = 1,
    page_size: int = 20,
) -> PageResponse[MovieListItemResource]:
    get_tag(tag_id)
    return movie_query_service.list_movie_items(
        MovieListFilter(
            tag_ids=[tag_id],
            years=years,
            status=status,
            collection_type=collection_type,
            director_name=director_name,
            maker_name=maker_name,
            heat_min=heat_min,
            heat_max=heat_max,
            cover_appeal_min=cover_appeal_min,
            cover_appeal_max=cover_appeal_max,
            media_appeal_min=media_appeal_min,
            media_appeal_max=media_appeal_max,
        ),
        sort=sort,
        page=page,
        page_size=page_size,
    )


def normalize_tags(reporter, language: str | None = None) -> dict[str, int]:
    target_language = normalize_language(language) or current_language()
    target_language = normalize_language(target_language) or "zh-CN"
    rows = list(Tag.select(Tag.id, Tag.name).order_by(Tag.id).tuples())
    stats = {
        "scanned": len(rows),
        "unchanged": 0,
        "renamed": 0,
        "merged": 0,
        "links_moved": 0,
    }

    for index, (tag_id, name) in enumerate(rows, start=1):
        target_name = resolve_tag_name(name, target_language)
        if target_name == name:
            stats["unchanged"] += 1
        else:
            action = _move_tag(tag_id, target_name, stats)
            stats[action if action in ("renamed", "merged") else "unchanged"] += 1

        if index == len(rows) or index % 25 == 0:
            reporter.emit(
                current=index,
                total=len(rows),
                text=translate(
                    "tasks.tag_name_normalize.progress.running",
                    current=index,
                    total=len(rows),
                    renamed=stats["renamed"],
                    merged=stats["merged"],
                    unchanged=stats["unchanged"],
                ),
                summary_patch=stats,
            )

    return stats


def _move_tag(tag_id: int, target_name: str, stats: dict[str, int]) -> str:
    with get_database().atomic():
        tag = Tag.get_or_none(Tag.id == tag_id)
        if tag is None:
            return "missing"

        target_tag = Tag.get_or_none(Tag.name == target_name)
        if target_tag is not None and target_tag.id != tag.id:
            stats["links_moved"] += _merge_into(tag, target_tag)
            return "merged"

        try:
            # 嵌套 atomic 会建 savepoint；唯一冲突只回滚改名，外层事务仍可继续合并。
            with get_database().atomic():
                tag.name = target_name
                tag.save(only=[Tag.name])
            return "renamed"
        except IntegrityError:
            target_tag = Tag.get(Tag.name == target_name)
            stats["links_moved"] += _merge_into(tag, target_tag)
            return "merged"


def _merge_into(source: Tag, target: Tag) -> int:
    cursor = get_database().execute_sql(
        """
        INSERT INTO movie_tag (movie_id, tag_id)
        SELECT movie_id, %s FROM movie_tag WHERE tag_id = %s
        ON CONFLICT (movie_id, tag_id) DO NOTHING
        """,
        (target.id, source.id),
    )
    moved = max(cursor.rowcount, 0)
    MovieTag.delete().where(MovieTag.tag == source).execute()
    source.delete_instance()
    return moved
