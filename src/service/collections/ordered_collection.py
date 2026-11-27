"""有序合集（Moment / Clip / Video）共用的 CRUD 与成员管理。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from peewee import IntegrityError, Model, chunked, fn

from src.common.errors import ApiError
from src.common.runtime_time import utc_now_for_db
from src.model.base import get_database
from src.schema.catalog.actors import ImageResource
from src.service.helpers import count_by_owner, ensure_unique_name, require_by_id


@dataclass(frozen=True, slots=True)
class OrderedCollectionSpec:
    """描述一类有序合集的模型映射与资源转换器。"""

    collection_model: type[Model]
    item_model: type[Model]
    member_model: type[Model]
    owner_field: Any
    member_field: Any
    entity_prefix: str
    collection_label: str
    member_entity_prefix: str
    member_label: str
    covers_fn: Callable[[list[int]], dict[int, ImageResource]]
    to_resource_fn: Callable[[Any, int, ImageResource | None], Any]
    member_details_key: str | None = None
    counts_fn: Callable[[list[int]], dict[int, int]] | None = None


def _normalize_name(name: str, label: str) -> str:
    normalized = name.strip()
    if not normalized:
        raise ApiError(422, "validation_error", f"{label} name cannot be empty")
    return normalized


def _normalize_description(description: str | None) -> str:
    return "" if description is None else description.strip()


def require_collection(spec: OrderedCollectionSpec, collection_id: int):
    return require_by_id(
        spec.collection_model,
        collection_id,
        spec.entity_prefix,
        error_message=f"{spec.collection_label} not found",
        error_details_key="collection_id",
    )


def require_member(spec: OrderedCollectionSpec, member_id: int):
    return require_by_id(
        spec.member_model,
        member_id,
        spec.member_entity_prefix,
        error_message=f"{spec.member_label} not found",
        error_details_key=spec.member_details_key,
    )


def _ensure_name_available(
    spec: OrderedCollectionSpec, name: str, exclude_id: int | None = None
) -> None:
    ensure_unique_name(
        spec.collection_model,
        name,
        exclude_id=exclude_id,
        error_code=f"{spec.entity_prefix}_name_conflict",
        error_message=f"{spec.collection_label} name already exists",
    )


def _collection_counts(
    spec: OrderedCollectionSpec, collection_ids: list[int]
) -> dict[int, int]:
    if spec.counts_fn is not None:
        return spec.counts_fn(collection_ids)
    return count_by_owner(spec.item_model, spec.owner_field, collection_ids)


def list_collections(spec: OrderedCollectionSpec) -> list:
    collections = list(
        spec.collection_model.select().order_by(
            spec.collection_model.updated_at.desc(),
            spec.collection_model.id.desc(),
        )
    )
    collection_ids = [collection.id for collection in collections]
    counts = _collection_counts(spec, collection_ids)
    covers = spec.covers_fn(collection_ids)
    return [
        spec.to_resource_fn(
            collection,
            counts.get(collection.id, 0),
            covers.get(collection.id),
        )
        for collection in collections
    ]


def create_collection(spec: OrderedCollectionSpec, payload):
    name = _normalize_name(payload.name, spec.collection_label)
    description = _normalize_description(payload.description)
    _ensure_name_available(spec, name)
    collection = spec.collection_model.create(name=name, description=description)
    return spec.to_resource_fn(collection, 0, None)


def get_collection(spec: OrderedCollectionSpec, collection_id: int):
    collection = require_collection(spec, collection_id)
    item_count = _collection_counts(spec, [collection.id]).get(collection.id, 0)
    cover = spec.covers_fn([collection.id]).get(collection.id) if item_count else None
    return spec.to_resource_fn(collection, item_count, cover)


def update_collection(spec: OrderedCollectionSpec, collection_id: int, payload):
    collection = require_collection(spec, collection_id)
    update_data = payload.model_dump(exclude_unset=True, by_alias=False)
    if not update_data:
        raise ApiError(422, "validation_error", "At least one field must be provided")
    if "name" in update_data and update_data["name"] is not None:
        name = _normalize_name(update_data["name"], spec.collection_label)
        if name != collection.name:
            _ensure_name_available(spec, name, exclude_id=collection.id)
        collection.name = name
    if "description" in update_data and update_data["description"] is not None:
        collection.description = _normalize_description(update_data["description"])
    collection.updated_at = utc_now_for_db()
    collection.save()
    return get_collection(spec, collection.id)


def delete_collection(spec: OrderedCollectionSpec, collection_id: int) -> None:
    require_collection(spec, collection_id).delete_instance()


def add_member(
    spec: OrderedCollectionSpec, collection_id: int, member_id: int
) -> None:
    """向有序合集追加单个成员（幂等），并在同一事务内刷新合集 updated_at。"""
    owner = require_collection(spec, collection_id)
    member = require_member(spec, member_id)
    item_model = spec.item_model
    owner_field = spec.owner_field
    member_field = spec.member_field
    if item_model.get_or_none(owner_field == owner, member_field == member) is not None:
        return
    touched_at = utc_now_for_db()
    try:
        with get_database().atomic():
            next_position = (
                item_model.select(fn.COALESCE(fn.MAX(item_model.position), -1))
                .where(owner_field == owner)
                .scalar()
            ) + 1
            item_model.create(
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


def remove_members(
    spec: OrderedCollectionSpec, collection_id: int, member_ids: Sequence[int]
) -> None:
    """从有序合集批量移除成员；不存在的静默跳过，有删除时刷新合集 updated_at。"""
    owner = require_collection(spec, collection_id)
    normalized = list(dict.fromkeys(member_ids))
    if not normalized:
        return
    with get_database().atomic():
        deleted = (
            spec.item_model.delete()
            .where(spec.owner_field == owner, spec.member_field.in_(normalized))
            .execute()
        )
        if deleted:
            owner.updated_at = utc_now_for_db()
            owner.save(only=[type(owner).updated_at])


def replace_members(
    spec: OrderedCollectionSpec, collection_id: int, member_ids: Sequence[int]
) -> None:
    """幂等地把有序合集成员替换为给定有序列表（去重保序，批量校验 + 批量写入）。"""
    owner = require_collection(spec, collection_id)
    ordered_ids = list(dict.fromkeys(member_ids))
    if ordered_ids:
        member_model = spec.member_model
        existing_ids = {
            row[0]
            for row in member_model.select(member_model.id)
            .where(member_model.id.in_(ordered_ids))
            .tuples()
        }
        for member_id in ordered_ids:
            if member_id not in existing_ids:
                require_member(spec, member_id)

    touched_at = utc_now_for_db()
    owner_key = spec.owner_field.name
    member_key = spec.member_field.name
    with get_database().atomic():
        spec.item_model.delete().where(spec.owner_field == owner).execute()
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
                spec.item_model.insert_many(batch).execute()
        owner.updated_at = touched_at
        owner.save(only=[type(owner).updated_at])
