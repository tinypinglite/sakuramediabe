"""片段合集 service：SQL 过滤已完成片段与数据库级分页，避免 GET 路径全表扫描与写副作用。"""

from __future__ import annotations

from peewee import fn

from src.model import ClipCollection, ClipCollectionItem, MediaClip
from src.schema.catalog.actors import ImageResource
from src.schema.collections.clips import (
    ClipCollectionClipItemResource,
    ClipCollectionResource,
)
from src.schema.common.pagination import PageResponse
from src.service.collections import ordered_collection
from src.service.collections.ordered_collection import OrderedCollectionSpec
from src.service.helpers import validate_page
from src.service.playback import media_clip_service


def collection_counts(collection_ids: list[int]) -> dict[int, int]:
    """按 SQL GROUP BY 统计各合集内已完成切片数量。"""
    if not collection_ids:
        return {}
    rows = (
        ClipCollectionItem.select(
            ClipCollectionItem.collection,
            fn.COUNT(ClipCollectionItem.id).alias("count"),
        )
        .join(MediaClip)
        .where(
            ClipCollectionItem.collection.in_(collection_ids),
            *media_clip_service.completed_clip_conditions(),
        )
        .group_by(ClipCollectionItem.collection)
        .tuples()
    )
    return {int(collection_id): int(count) for collection_id, count in rows}


def _collection_covers(collection_ids: list[int]) -> dict[int, ImageResource]:
    """用 PostgreSQL DISTINCT ON 一次取每个合集最前有效切片的封面图。"""
    if not collection_ids:
        return {}
    first_items = list(
        ClipCollectionItem.select(ClipCollectionItem, MediaClip)
        .join(MediaClip)
        .where(
            ClipCollectionItem.collection.in_(collection_ids),
            *media_clip_service.completed_clip_conditions(),
        )
        .distinct(ClipCollectionItem.collection)
        .order_by(
            ClipCollectionItem.collection,
            ClipCollectionItem.position,
            ClipCollectionItem.id,
        )
    )
    if not first_items:
        return {}
    cover_map = media_clip_service.load_cover_map([item.clip for item in first_items])
    covers: dict[int, ImageResource] = {}
    for item in first_items:
        cover = cover_map.get((item.clip.media_id, item.clip.start_offset_seconds))
        if cover is not None:
            covers[item.collection_id] = cover
    return covers


def _to_resource(
    collection: ClipCollection,
    item_count: int,
    cover_image: ImageResource | None = None,
) -> ClipCollectionResource:
    return ClipCollectionResource(
        id=collection.id,
        name=collection.name,
        description=collection.description,
        clip_count=item_count,
        cover_image=cover_image if item_count else None,
        created_at=collection.created_at,
        updated_at=collection.updated_at,
    )


_SPEC = OrderedCollectionSpec(
    collection_model=ClipCollection,
    item_model=ClipCollectionItem,
    member_model=MediaClip,
    owner_field=ClipCollectionItem.collection,
    member_field=ClipCollectionItem.clip,
    entity_prefix="clip_collection",
    collection_label="Clip collection",
    member_entity_prefix="media_clip",
    member_label="Media clip",
    member_details_key="clip_id",
    counts_fn=collection_counts,
    covers_fn=_collection_covers,
    to_resource_fn=_to_resource,
)


def list_collections() -> list[ClipCollectionResource]:
    return ordered_collection.list_collections(_SPEC)


def create_collection(payload) -> ClipCollectionResource:
    return ordered_collection.create_collection(_SPEC, payload)


def get_collection(collection_id: int) -> ClipCollectionResource:
    return ordered_collection.get_collection(_SPEC, collection_id)


def update_collection(collection_id: int, payload) -> ClipCollectionResource:
    return ordered_collection.update_collection(_SPEC, collection_id, payload)


def delete_collection(collection_id: int) -> None:
    ordered_collection.delete_collection(_SPEC, collection_id)


def list_collection_clips(
    collection_id: int,
    page: int = 1,
    page_size: int = 20,
) -> PageResponse[ClipCollectionClipItemResource]:
    ordered_collection.require_collection(_SPEC, collection_id)
    validate_page(page, page_size, error_code="invalid_clip_collection_filter")
    base_query = (
        ClipCollectionItem.select(ClipCollectionItem, MediaClip)
        .join(MediaClip)
        .where(
            ClipCollectionItem.collection == collection_id,
            *media_clip_service.completed_clip_conditions(),
        )
    )
    total = base_query.count()
    start = (page - 1) * page_size
    items = list(
        base_query.order_by(ClipCollectionItem.position, ClipCollectionItem.id)
        .offset(start)
        .limit(page_size)
    )
    cover_map = media_clip_service.load_cover_map([item.clip for item in items])
    resources = [
        ClipCollectionClipItemResource(
            **media_clip_service.clip_resource_fields(
                item.clip,
                cover_map.get((item.clip.media_id, item.clip.start_offset_seconds)),
            ),
            position=item.position,
        )
        for item in items
    ]
    return PageResponse[ClipCollectionClipItemResource](
        items=resources,
        page=page,
        page_size=page_size,
        total=total,
    )


def add_clip(collection_id: int, clip_id: int) -> None:
    ordered_collection.add_member(_SPEC, collection_id, clip_id)


def remove_clip(collection_id: int, clip_id: int) -> None:
    ordered_collection.remove_members(_SPEC, collection_id, [clip_id])


def set_clips(collection_id: int, clip_ids: list[int]) -> None:
    ordered_collection.replace_members(_SPEC, collection_id, clip_ids)
