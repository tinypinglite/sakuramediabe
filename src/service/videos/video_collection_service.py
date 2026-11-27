"""视频合集（VideoCollection）service：合集增删改查、成员管理与顺序维护。"""

from __future__ import annotations

from peewee import JOIN, IntegrityError, fn

from src.common import build_signed_media_url
from src.model import (
    Image,
    MediaLibrary,
    VideoCollection,
    VideoCollectionItem,
    VideoItem,
)
from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_REGISTRY,
    ProviderUnavailableError,
)
from src.schema.catalog.actors import ImageResource
from src.schema.common.pagination import PageResponse
from src.schema.videos.collections import (
    VideoCollectionItemResource,
    VideoCollectionResource,
)
from src.service.collections.ordered_collection_base import OrderedCollectionServiceBase
from src.service.helpers import validate_page
from src.service.videos.video_item_service import VideoItemService


class VideoCollectionService(OrderedCollectionServiceBase):
    COLLECTION_MODEL = VideoCollection
    ITEM_MODEL = VideoCollectionItem
    MEMBER_MODEL = VideoItem
    OWNER_FIELD = VideoCollectionItem.collection
    MEMBER_FIELD = VideoCollectionItem.video_item
    ENTITY_PREFIX = "video_collection"
    COLLECTION_LABEL = "Video collection"
    MEMBER_ENTITY_PREFIX = "video_item"
    MEMBER_LABEL = "Video item"

    @classmethod
    def _collection_covers(cls, collection_ids: list[int]) -> dict[int, ImageResource]:
        """批量取各合集封面：每个合集按 position/id 最前的成员，单条 DISTINCT ON 查询。"""
        if not collection_ids:
            return {}
        first_items = (
            VideoCollectionItem.select(VideoCollectionItem.collection, VideoItem, Image)
            .join(VideoItem)
            .join(Image, JOIN.LEFT_OUTER, on=(VideoItem.cover_image == Image.id))
            .where(VideoCollectionItem.collection.in_(collection_ids))
            .order_by(
                VideoCollectionItem.collection.asc(),
                VideoCollectionItem.position.asc(),
                VideoCollectionItem.id.asc(),
            )
            .distinct(VideoCollectionItem.collection)
        )
        return {
            first_item.collection_id: ImageResource.from_attributes_model(
                first_item.video_item.cover_image
            )
            for first_item in first_items
            if first_item.video_item.cover_image_id is not None
        }

    @classmethod
    def _to_resource(
        cls,
        collection: VideoCollection,
        item_count: int,
        cover_image: ImageResource | None = None,
    ) -> VideoCollectionResource:
        return VideoCollectionResource.from_collection(
            collection,
            item_count=item_count,
            cover_image=cover_image if item_count else None,
        )

    @classmethod
    def get_or_create_by_name(
        cls, name: str, description: str | None = None
    ) -> VideoCollection:
        """按名称获取或创建合集；已存在的合集原样复用，不覆盖其名字与描述。"""
        normalized = (name or "").strip()
        if not normalized:
            raise ValueError("合集名称不能为空")
        if len(normalized) > 255:
            raise ValueError("合集名称不能超过 255 个字符")
        existing = VideoCollection.get_or_none(VideoCollection.name == normalized)
        if existing is not None:
            return existing
        try:
            return VideoCollection.create(
                name=normalized, description=(description or "").strip()
            )
        except IntegrityError:
            collection = VideoCollection.get_or_none(VideoCollection.name == normalized)
            if collection is None:
                raise
            return collection

    @classmethod
    def list_collection_items(
        cls,
        collection_id: int,
        sort: str | None = None,
        page: int = 1,
        page_size: int = 20,
        include_play_url: bool = False,
    ) -> PageResponse[VideoCollectionItemResource]:
        collection = cls._require_collection(collection_id)
        validate_page(page, page_size, error_code="invalid_video_filter")
        total = (
            VideoCollectionItem.select()
            .where(VideoCollectionItem.collection == collection)
            .count()
        )
        items = cls._query_item_resources(
            collection,
            sort=sort,
            include_play_url=include_play_url,
            offset=(page - 1) * page_size,
            limit=page_size,
        )
        return PageResponse[VideoCollectionItemResource](
            items=items, page=page, page_size=page_size, total=total
        )

    @classmethod
    def _query_item_resources(
        cls,
        collection: VideoCollection,
        *,
        sort: str | None = None,
        include_play_url: bool = False,
        offset: int | None = None,
        limit: int | None = None,
    ) -> list[VideoCollectionItemResource]:
        first_media, first_media_id = VideoItemService.first_media_alias()
        first_library = MediaLibrary.alias()
        order_by = VideoItemService.build_video_order(
            sort,
            first_media=first_media,
            default_sort="position:asc",
            extra_columns={"position": VideoCollectionItem.position},
            tie_breaker=VideoCollectionItem.id,
        )
        query = (
            VideoCollectionItem.select(
                VideoCollectionItem,
                VideoItem,
                Image,
                fn.COALESCE(first_media.duration_seconds, 0).alias("first_duration_seconds"),
                fn.COALESCE(first_media.file_size_bytes, 0).alias("first_file_size_bytes"),
                fn.COALESCE(first_media.resolution, "").alias("first_resolution"),
                fn.COALESCE(first_media.id, 0).alias("play_media_id"),
                fn.COALESCE(first_library.provider_key, "").alias("play_provider_key"),
            )
            .join(VideoItem)
            .join(Image, JOIN.LEFT_OUTER, on=(VideoItem.cover_image == Image.id))
            .switch(VideoItem)
            .join(first_media_id, JOIN.LEFT_OUTER, on=(first_media_id.c.owner_id == VideoItem.id))
            .join(
                first_media,
                JOIN.LEFT_OUTER,
                on=(first_media.id == first_media_id.c.first_media_id),
            )
            .join(first_library, JOIN.LEFT_OUTER, on=(first_media.library == first_library.id))
            .where(VideoCollectionItem.collection == collection)
            .order_by(*order_by)
        )
        if offset:
            query = query.offset(offset)
        if limit is not None:
            query = query.limit(limit)
        links = list(query)
        stats = VideoItemService.media_stats([link.video_item_id for link in links])
        items: list[VideoCollectionItemResource] = []
        for link in links:
            media_count, can_play = stats.get(link.video_item_id, (0, False))
            play_url = None
            if include_play_url and link.play_media_id:
                try:
                    bundle = MEDIA_PROVIDER_REGISTRY.require(link.play_provider_key)
                except ProviderUnavailableError:
                    can_play = False
                else:
                    play_url = build_signed_media_url(
                        link.play_media_id, delivery=bundle.playback_deliveries[0]
                    )
            cover_width, cover_height = VideoItemService.parse_resolution(
                link.first_resolution
            )
            items.append(
                VideoCollectionItemResource(
                    position=link.position,
                    play_url=play_url,
                    first_media_id=link.play_media_id or None,
                    play_provider_key=link.play_provider_key or None,
                    video=VideoItemService.to_list_item(
                        link.video_item,
                        media_count,
                        can_play,
                        duration_seconds=link.first_duration_seconds,
                        file_size_bytes=link.first_file_size_bytes,
                        cover_width=cover_width,
                        cover_height=cover_height,
                    ),
                )
            )
        return items

    @classmethod
    def add_video(cls, collection_id: int, video_item_id: int) -> None:
        cls._add_member(collection_id, video_item_id)

    @classmethod
    def remove_videos(cls, collection_id: int, video_ids: list[int]) -> None:
        cls._remove_members(collection_id, video_ids)

    @classmethod
    def set_videos(cls, collection_id: int, video_item_ids: list[int]) -> None:
        cls._replace_members(collection_id, video_item_ids)
