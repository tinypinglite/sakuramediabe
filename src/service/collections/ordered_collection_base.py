"""有序合集（Moment / Clip / Video）共用的 CRUD 与成员管理基类。

不包含 PlaylistService：播放列表有系统预设与智能筛选语义，保持独立避免引入分支抽象。
"""

from __future__ import annotations

from typing import Any

from src.common.errors import ApiError
from src.common.runtime_time import utc_now_for_db
from src.schema.catalog.actors import ImageResource
from src.service.helpers import (
    add_ordered_member,
    count_by_owner,
    ensure_unique_name,
    remove_ordered_members,
    replace_ordered_members,
    require_by_id,
)


class OrderedCollectionServiceBase:
    COLLECTION_MODEL: Any
    ITEM_MODEL: Any
    MEMBER_MODEL: Any
    OWNER_FIELD: Any
    MEMBER_FIELD: Any
    ENTITY_PREFIX: str
    COLLECTION_LABEL: str
    MEMBER_ENTITY_PREFIX: str
    MEMBER_LABEL: str
    MEMBER_DETAILS_KEY: str | None = None

    @classmethod
    def _normalize_name(cls, name: str) -> str:
        normalized = name.strip()
        if not normalized:
            raise ApiError(
                422, "validation_error", f"{cls.COLLECTION_LABEL} name cannot be empty"
            )
        return normalized

    @staticmethod
    def _normalize_description(description: str | None) -> str:
        return "" if description is None else description.strip()

    @classmethod
    def _require_collection(cls, collection_id: int):
        return require_by_id(
            cls.COLLECTION_MODEL,
            collection_id,
            cls.ENTITY_PREFIX,
            error_message=f"{cls.COLLECTION_LABEL} not found",
            error_details_key="collection_id",
        )

    @classmethod
    def _require_member(cls, member_id: int):
        return require_by_id(
            cls.MEMBER_MODEL,
            member_id,
            cls.MEMBER_ENTITY_PREFIX,
            error_message=f"{cls.MEMBER_LABEL} not found",
            error_details_key=cls.MEMBER_DETAILS_KEY,
        )

    @classmethod
    def _ensure_name_available(cls, name: str, exclude_id: int | None = None) -> None:
        ensure_unique_name(
            cls.COLLECTION_MODEL,
            name,
            exclude_id=exclude_id,
            error_code=f"{cls.ENTITY_PREFIX}_name_conflict",
            error_message=f"{cls.COLLECTION_LABEL} name already exists",
        )

    @classmethod
    def _collection_counts(cls, collection_ids: list[int]) -> dict[int, int]:
        return count_by_owner(cls.ITEM_MODEL, cls.OWNER_FIELD, collection_ids)

    @classmethod
    def _collection_covers(cls, collection_ids: list[int]) -> dict[int, ImageResource]:
        raise NotImplementedError

    @classmethod
    def _to_resource(
        cls,
        collection,
        item_count: int,
        cover_image: ImageResource | None = None,
    ):
        raise NotImplementedError

    @classmethod
    def list_collections(cls) -> list:
        collections = list(
            cls.COLLECTION_MODEL.select().order_by(
                cls.COLLECTION_MODEL.updated_at.desc(),
                cls.COLLECTION_MODEL.id.desc(),
            )
        )
        collection_ids = [collection.id for collection in collections]
        counts = cls._collection_counts(collection_ids)
        covers = cls._collection_covers(collection_ids)
        return [
            cls._to_resource(
                collection,
                counts.get(collection.id, 0),
                covers.get(collection.id),
            )
            for collection in collections
        ]

    @classmethod
    def create_collection(cls, payload):
        name = cls._normalize_name(payload.name)
        description = cls._normalize_description(payload.description)
        cls._ensure_name_available(name)
        collection = cls.COLLECTION_MODEL.create(name=name, description=description)
        return cls._to_resource(collection, 0)

    @classmethod
    def get_collection(cls, collection_id: int):
        collection = cls._require_collection(collection_id)
        item_count = cls._collection_counts([collection.id]).get(collection.id, 0)
        cover = (
            cls._collection_covers([collection.id]).get(collection.id)
            if item_count
            else None
        )
        return cls._to_resource(collection, item_count, cover)

    @classmethod
    def update_collection(cls, collection_id: int, payload):
        collection = cls._require_collection(collection_id)
        update_data = payload.model_dump(exclude_unset=True, by_alias=False)
        if not update_data:
            raise ApiError(
                422, "validation_error", "At least one field must be provided"
            )
        if "name" in update_data and update_data["name"] is not None:
            name = cls._normalize_name(update_data["name"])
            if name != collection.name:
                cls._ensure_name_available(name, exclude_id=collection.id)
            collection.name = name
        if "description" in update_data and update_data["description"] is not None:
            collection.description = cls._normalize_description(
                update_data["description"]
            )
        collection.updated_at = utc_now_for_db()
        collection.save()
        return cls.get_collection(collection.id)

    @classmethod
    def delete_collection(cls, collection_id: int) -> None:
        cls._require_collection(collection_id).delete_instance()

    @classmethod
    def _add_member(cls, collection_id: int, member_id: int) -> None:
        add_ordered_member(
            cls.ITEM_MODEL,
            cls._require_collection(collection_id),
            cls._require_member(member_id),
            owner_field=cls.OWNER_FIELD,
            member_field=cls.MEMBER_FIELD,
        )

    @classmethod
    def _remove_members(cls, collection_id: int, member_ids: list[int]) -> None:
        remove_ordered_members(
            cls.ITEM_MODEL,
            cls._require_collection(collection_id),
            member_ids,
            owner_field=cls.OWNER_FIELD,
            member_field=cls.MEMBER_FIELD,
        )

    @classmethod
    def _replace_members(cls, collection_id: int, member_ids: list[int]) -> None:
        replace_ordered_members(
            cls.ITEM_MODEL,
            cls._require_collection(collection_id),
            member_ids,
            owner_field=cls.OWNER_FIELD,
            member_field=cls.MEMBER_FIELD,
            member_model=cls.MEMBER_MODEL,
            require_member=cls._require_member,
        )
