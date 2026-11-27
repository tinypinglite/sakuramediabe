from src.model import (
    Image,
    MediaPoint,
    MomentCollection,
    MomentCollectionItem,
)
from src.schema.catalog.actors import ImageResource
from src.schema.collections.moments import (
    MomentCollectionPointItemResource,
    MomentCollectionResource,
    MomentCollectionSummary,
)
from src.schema.common.pagination import PageResponse
from src.service.collections import ordered_collection
from src.service.collections.ordered_collection import OrderedCollectionSpec
from src.service.helpers import validate_page


def _collection_covers(collection_ids: list[int]) -> dict[int, ImageResource]:
    if not collection_ids:
        return {}
    items = (
        MomentCollectionItem.select(MomentCollectionItem, MediaPoint, Image)
        .join(MediaPoint)
        .join(Image)
        .where(MomentCollectionItem.collection.in_(collection_ids))
        .distinct(MomentCollectionItem.collection)
        .order_by(
            MomentCollectionItem.collection,
            MomentCollectionItem.position,
            MomentCollectionItem.id,
        )
    )
    return {
        item.collection_id: ImageResource.from_attributes_model(item.point.image)
        for item in items
    }


def _to_resource(
    collection: MomentCollection,
    item_count: int,
    cover_image: ImageResource | None = None,
) -> MomentCollectionResource:
    return MomentCollectionResource(
        id=collection.id,
        name=collection.name,
        description=collection.description,
        point_count=item_count,
        cover_image=cover_image if item_count else None,
        created_at=collection.created_at,
        updated_at=collection.updated_at,
    )


_SPEC = OrderedCollectionSpec(
    collection_model=MomentCollection,
    item_model=MomentCollectionItem,
    member_model=MediaPoint,
    owner_field=MomentCollectionItem.collection,
    member_field=MomentCollectionItem.point,
    entity_prefix="moment_collection",
    collection_label="Moment collection",
    member_entity_prefix="media_point",
    member_label="Media point",
    member_details_key="point_id",
    covers_fn=_collection_covers,
    to_resource_fn=_to_resource,
)


def list_collections() -> list[MomentCollectionResource]:
    return ordered_collection.list_collections(_SPEC)


def create_collection(payload) -> MomentCollectionResource:
    return ordered_collection.create_collection(_SPEC, payload)


def get_collection(collection_id: int) -> MomentCollectionResource:
    return ordered_collection.get_collection(_SPEC, collection_id)


def update_collection(collection_id: int, payload) -> MomentCollectionResource:
    return ordered_collection.update_collection(_SPEC, collection_id, payload)


def delete_collection(collection_id: int) -> None:
    ordered_collection.delete_collection(_SPEC, collection_id)


def list_collection_points(
    collection_id: int,
    page: int = 1,
    page_size: int = 20,
) -> PageResponse[MomentCollectionPointItemResource]:
    ordered_collection.require_collection(_SPEC, collection_id)
    validate_page(page, page_size, error_code="invalid_moment_collection_filter")
    total = (
        MomentCollectionItem.select()
        .where(MomentCollectionItem.collection == collection_id)
        .count()
    )
    start = (page - 1) * page_size
    items = list(
        MomentCollectionItem.select(MomentCollectionItem, MediaPoint, Image)
        .join(MediaPoint)
        .join(Image)
        .where(MomentCollectionItem.collection == collection_id)
        .order_by(MomentCollectionItem.position, MomentCollectionItem.id)
        .offset(start)
        .limit(page_size)
    )
    resources = [
        MomentCollectionPointItemResource(
            point_id=item.point_id,
            media_id=item.point.media_id,
            movie_number=item.point.movie_number,
            video_item_id=item.point.video_item_id,
            thumbnail_id=item.point.thumbnail_id,
            offset_seconds=item.point.offset_seconds,
            image=ImageResource.from_attributes_model(item.point.image),
            created_at=item.point.created_at,
            position=item.position,
        )
        for item in items
    ]
    return PageResponse[MomentCollectionPointItemResource](
        items=resources,
        page=page,
        page_size=page_size,
        total=total,
    )


def add_point(collection_id: int, point_id: int) -> None:
    ordered_collection.add_member(_SPEC, collection_id, point_id)


def remove_point(collection_id: int, point_id: int) -> None:
    ordered_collection.remove_members(_SPEC, collection_id, [point_id])


def set_points(collection_id: int, point_ids: list[int]) -> None:
    ordered_collection.replace_members(_SPEC, collection_id, point_ids)


def list_point_collections(point_id: int) -> list[MomentCollectionSummary]:
    ordered_collection.require_member(_SPEC, point_id)
    return [
        MomentCollectionSummary(id=item.collection_id, name=item.collection.name)
        for item in (
            MomentCollectionItem.select(MomentCollectionItem, MomentCollection)
            .join(MomentCollection)
            .where(MomentCollectionItem.point == point_id)
            .order_by(MomentCollection.updated_at.desc(), MomentCollection.id.desc())
        )
    ]
