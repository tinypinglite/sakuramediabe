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
from src.service.collections.ordered_collection_base import OrderedCollectionServiceBase
from src.service.helpers import validate_page


class MomentCollectionService(OrderedCollectionServiceBase):
    COLLECTION_MODEL = MomentCollection
    ITEM_MODEL = MomentCollectionItem
    MEMBER_MODEL = MediaPoint
    OWNER_FIELD = MomentCollectionItem.collection
    MEMBER_FIELD = MomentCollectionItem.point
    ENTITY_PREFIX = "moment_collection"
    COLLECTION_LABEL = "Moment collection"
    MEMBER_ENTITY_PREFIX = "media_point"
    MEMBER_LABEL = "Media point"
    MEMBER_DETAILS_KEY = "point_id"

    @classmethod
    def _collection_covers(cls, collection_ids: list[int]) -> dict[int, ImageResource]:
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

    @classmethod
    def _to_resource(
        cls,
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

    @classmethod
    def list_collection_points(
        cls,
        collection_id: int,
        page: int = 1,
        page_size: int = 20,
    ) -> PageResponse[MomentCollectionPointItemResource]:
        cls._require_collection(collection_id)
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

    @classmethod
    def add_point(cls, collection_id: int, point_id: int) -> None:
        cls._add_member(collection_id, point_id)

    @classmethod
    def remove_point(cls, collection_id: int, point_id: int) -> None:
        cls._remove_members(collection_id, [point_id])

    @classmethod
    def set_points(cls, collection_id: int, point_ids: list[int]) -> None:
        cls._replace_members(collection_id, point_ids)

    @classmethod
    def list_point_collections(cls, point_id: int) -> list[MomentCollectionSummary]:
        cls._require_member(point_id)
        return [
            MomentCollectionSummary(id=item.collection_id, name=item.collection.name)
            for item in (
                MomentCollectionItem.select(MomentCollectionItem, MomentCollection)
                .join(MomentCollection)
                .where(MomentCollectionItem.point == point_id)
                .order_by(MomentCollection.updated_at.desc(), MomentCollection.id.desc())
            )
        ]
