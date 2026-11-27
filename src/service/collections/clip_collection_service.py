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
from src.service.collections.ordered_collection_base import OrderedCollectionServiceBase
from src.service.helpers import validate_page
from src.service.playback.media_clip_service import MediaClipService


class ClipCollectionService(OrderedCollectionServiceBase):
    COLLECTION_MODEL = ClipCollection
    ITEM_MODEL = ClipCollectionItem
    MEMBER_MODEL = MediaClip
    OWNER_FIELD = ClipCollectionItem.collection
    MEMBER_FIELD = ClipCollectionItem.clip
    ENTITY_PREFIX = "clip_collection"
    COLLECTION_LABEL = "Clip collection"
    MEMBER_ENTITY_PREFIX = "media_clip"
    MEMBER_LABEL = "Media clip"
    MEMBER_DETAILS_KEY = "clip_id"

    @classmethod
    def collection_counts(cls, collection_ids: list[int]) -> dict[int, int]:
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
                *MediaClipService.completed_clip_conditions(),
            )
            .group_by(ClipCollectionItem.collection)
            .tuples()
        )
        return {int(collection_id): int(count) for collection_id, count in rows}

    @classmethod
    def _collection_counts(cls, collection_ids: list[int]) -> dict[int, int]:
        return cls.collection_counts(collection_ids)

    @classmethod
    def _collection_covers(cls, collection_ids: list[int]) -> dict[int, ImageResource]:
        """用 PostgreSQL DISTINCT ON 一次取每个合集最前有效切片的封面图。"""
        if not collection_ids:
            return {}
        first_items = list(
            ClipCollectionItem.select(ClipCollectionItem, MediaClip)
            .join(MediaClip)
            .where(
                ClipCollectionItem.collection.in_(collection_ids),
                *MediaClipService.completed_clip_conditions(),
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
        cover_map = MediaClipService.load_cover_map([item.clip for item in first_items])
        covers: dict[int, ImageResource] = {}
        for item in first_items:
            cover = cover_map.get((item.clip.media_id, item.clip.start_offset_seconds))
            if cover is not None:
                covers[item.collection_id] = cover
        return covers

    @classmethod
    def _to_resource(
        cls,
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

    @classmethod
    def list_collection_clips(
        cls,
        collection_id: int,
        page: int = 1,
        page_size: int = 20,
    ) -> PageResponse[ClipCollectionClipItemResource]:
        cls._require_collection(collection_id)
        validate_page(page, page_size, error_code="invalid_clip_collection_filter")
        base_query = (
            ClipCollectionItem.select(ClipCollectionItem, MediaClip)
            .join(MediaClip)
            .where(
                ClipCollectionItem.collection == collection_id,
                *MediaClipService.completed_clip_conditions(),
            )
        )
        total = base_query.count()
        start = (page - 1) * page_size
        items = list(
            base_query.order_by(ClipCollectionItem.position, ClipCollectionItem.id)
            .offset(start)
            .limit(page_size)
        )
        cover_map = MediaClipService.load_cover_map([item.clip for item in items])
        resources = [
            ClipCollectionClipItemResource(
                **MediaClipService.clip_resource_fields(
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

    @classmethod
    def add_clip(cls, collection_id: int, clip_id: int) -> None:
        cls._add_member(collection_id, clip_id)

    @classmethod
    def remove_clip(cls, collection_id: int, clip_id: int) -> None:
        cls._remove_members(collection_id, [clip_id])

    @classmethod
    def set_clips(cls, collection_id: int, clip_ids: list[int]) -> None:
        cls._replace_members(collection_id, clip_ids)
