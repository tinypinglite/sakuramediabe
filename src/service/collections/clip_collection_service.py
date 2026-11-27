"""片段合集 service。

负责片段合集（跨影片、有序、可连续播放）的增删改查与成员维护。
成员资源构建复用 ``MediaClipService``，封面/串流 URL 与片段接口保持一致。
阅读入口建议从 ``list_collections``、``list_collection_clips``、``set_clips`` 开始。
"""


from src.api.exception.errors import ApiError
from src.common.runtime_time import utc_now_for_db
from src.common.service_helpers import (
    add_ordered_member,
    ensure_unique_name,
    remove_ordered_members,
    replace_ordered_members,
    require_by_id,
    validate_page,
)
from src.model import ClipCollection, ClipCollectionItem, MediaClip
from src.schema.catalog.actors import ImageResource
from src.schema.collections.clips import (
    ClipCollectionClipItemResource,
    ClipCollectionCreateRequest,
    ClipCollectionResource,
    ClipCollectionUpdateRequest,
)
from src.schema.common.pagination import PageResponse
from src.service.playback.media_clip_service import MediaClipService


class ClipCollectionService:
    @staticmethod
    def _normalize_name(name: str) -> str:
        normalized = name.strip()
        if not normalized:
            raise ApiError(422, "validation_error", "Clip collection name cannot be empty")
        return normalized

    @staticmethod
    def _normalize_description(description: str | None) -> str:
        if description is None:
            return ""
        return description.strip()

    @classmethod
    def _ensure_name_available(cls, name: str, exclude_id: int | None = None) -> None:
        ensure_unique_name(
            ClipCollection,
            name,
            exclude_id=exclude_id,
            error_code="clip_collection_name_conflict",
            error_message="Clip collection name already exists",
        )

    @staticmethod
    def _require_collection(collection_id: int) -> ClipCollection:
        return require_by_id(
            ClipCollection,
            collection_id,
            "clip_collection",
            error_message="Clip collection not found",
            error_details_key="collection_id",
        )

    @staticmethod
    def _require_clip(clip_id: int) -> MediaClip:
        return require_by_id(MediaClip, clip_id, "media_clip", error_message="Media clip not found", error_details_key="clip_id")

    @classmethod
    def _valid_collection_items(cls, collection_ids: list[int]) -> list[ClipCollectionItem]:
        if not collection_ids:
            return []
        items = list(
            ClipCollectionItem.select(ClipCollectionItem, MediaClip)
            .join(MediaClip)
            .where(ClipCollectionItem.collection.in_(collection_ids))
        )
        valid_clip_ids = {
            clip.id for clip in MediaClipService.valid_clips([item.clip for item in items])
        }
        return [item for item in items if item.clip_id in valid_clip_ids]

    @classmethod
    def _collection_overviews(
        cls, collection_ids: list[int]
    ) -> tuple[dict[int, int], dict[int, ImageResource | None]]:
        """一次取所有合集的成员计数与封面，供列表/详情页避免逐合集查询（N+1）。

        成员只加载一遍；封面取每个合集按 position/id 最前的有效片段的区间首帧。
        """
        items = cls._valid_collection_items(collection_ids)
        counts: dict[int, int] = {}
        first_items: dict[int, ClipCollectionItem] = {}
        for item in items:
            counts[item.collection_id] = counts.get(item.collection_id, 0) + 1
            current = first_items.get(item.collection_id)
            if current is None or (item.position, item.id) < (
                current.position,
                current.id,
            ):
                first_items[item.collection_id] = item
        cover_map = MediaClipService.load_cover_map(
            [item.clip for item in first_items.values()]
        )
        covers = {
            collection_id: cover_map.get(
                (item.clip.media_id, item.clip.start_offset_seconds)
            )
            for collection_id, item in first_items.items()
        }
        return counts, covers

    @classmethod
    def _to_resource(
        cls,
        collection: ClipCollection,
        clip_count: int,
        cover_image: ImageResource | None = None,
    ) -> ClipCollectionResource:
        return ClipCollectionResource(
            id=collection.id,
            name=collection.name,
            description=collection.description,
            clip_count=clip_count,
            cover_image=cover_image if clip_count else None,
            created_at=collection.created_at,
            updated_at=collection.updated_at,
        )

    @classmethod
    def list_collections(cls) -> list[ClipCollectionResource]:
        collections = list(
            ClipCollection.select().order_by(
                ClipCollection.updated_at.desc(), ClipCollection.id.desc()
            )
        )
        counts, covers = cls._collection_overviews(
            [collection.id for collection in collections]
        )
        return [
            cls._to_resource(
                collection,
                counts.get(collection.id, 0),
                covers.get(collection.id),
            )
            for collection in collections
        ]

    @classmethod
    def create_collection(cls, payload: ClipCollectionCreateRequest) -> ClipCollectionResource:
        name = cls._normalize_name(payload.name)
        description = cls._normalize_description(payload.description)
        cls._ensure_name_available(name)
        collection = ClipCollection.create(name=name, description=description)
        return cls._to_resource(collection, 0)

    @classmethod
    def get_collection(cls, collection_id: int) -> ClipCollectionResource:
        collection = cls._require_collection(collection_id)
        counts, covers = cls._collection_overviews([collection.id])
        return cls._to_resource(
            collection, counts.get(collection.id, 0), covers.get(collection.id)
        )

    @classmethod
    def update_collection(
        cls, collection_id: int, payload: ClipCollectionUpdateRequest
    ) -> ClipCollectionResource:
        collection = cls._require_collection(collection_id)
        update_data = payload.model_dump(exclude_unset=True, by_alias=False)
        if not update_data:
            raise ApiError(422, "validation_error", "At least one field must be provided")

        if "name" in update_data:
            name = cls._normalize_name(update_data["name"])
            if name != collection.name:
                cls._ensure_name_available(name, exclude_id=collection.id)
            collection.name = name
        if "description" in update_data:
            collection.description = cls._normalize_description(update_data["description"])

        collection.updated_at = utc_now_for_db()
        collection.save()
        return cls.get_collection(collection.id)

    @classmethod
    def delete_collection(cls, collection_id: int) -> None:
        collection = cls._require_collection(collection_id)
        # 仅删合集，成员关系 ClipCollectionItem 由外键 CASCADE 清理，不动片段本体。
        collection.delete_instance()

    @classmethod
    def list_collection_clips(
        cls,
        collection_id: int,
        page: int = 1,
        page_size: int = 20,
    ) -> PageResponse[ClipCollectionClipItemResource]:
        cls._require_collection(collection_id)
        validate_page(page, page_size, error_code="invalid_clip_collection_filter")
        items = cls._valid_collection_items([collection_id])
        items.sort(key=lambda item: (item.position, item.id))
        total = len(items)
        start = (page - 1) * page_size
        items = items[start : start + page_size]
        clips = [item.clip for item in items]
        cover_map = MediaClipService.load_cover_map(clips)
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
        add_ordered_member(
            ClipCollectionItem,
            cls._require_collection(collection_id),
            cls._require_clip(clip_id),
            owner_field=ClipCollectionItem.collection,
            member_field=ClipCollectionItem.clip,
        )

    @classmethod
    def remove_clip(cls, collection_id: int, clip_id: int) -> None:
        remove_ordered_members(
            ClipCollectionItem,
            cls._require_collection(collection_id),
            [clip_id],
            owner_field=ClipCollectionItem.collection,
            member_field=ClipCollectionItem.clip,
        )

    @classmethod
    def set_clips(cls, collection_id: int, clip_ids: list[int]) -> None:
        """幂等地把合集成员设置为给定有序列表，既覆盖重排也覆盖批量设置成员。"""
        replace_ordered_members(
            ClipCollectionItem,
            cls._require_collection(collection_id),
            clip_ids,
            owner_field=ClipCollectionItem.collection,
            member_field=ClipCollectionItem.clip,
            member_model=MediaClip,
            require_member=cls._require_clip,
        )
