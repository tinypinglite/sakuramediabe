"""媒体时刻（MediaPoint）查询、创建与删除服务。"""

from __future__ import annotations

from uuid import uuid4

from src.common.errors import ApiError
from src.common.image_store import delete_image_file, read_image_bytes, write_image_file
from src.common.media_paths import media_point_image_relative_path
from src.common.text_search import split_search_terms
from src.model import (
    Image,
    Media,
    MediaPoint,
    MediaThumbnail,
    MomentCollectionItem,
    VideoItem,
    get_database,
)
from src.schema.catalog.actors import ImageResource
from src.schema.common.pagination import PageResponse
from src.schema.playback.media import (
    MediaPointCreateRequest,
    MediaPointKind,
    MediaPointListItemResource,
    MediaPointResource,
)
from src.service.catalog import image_cleanup_service
from src.service.helpers import (
    require_by_id,
    require_record,
    resolve_sort,
    validate_page,
)
from src.service.playback.search_filters import keyword_conditions

MEDIA_POINT_SORT_FIELDS = {
    "created_at:desc": [MediaPoint.created_at.desc(), MediaPoint.id.desc()],
    "created_at:asc": [MediaPoint.created_at.asc(), MediaPoint.id.asc()],
}


def _video_title_conditions(term: str) -> list:
    """视频时刻按视频标题匹配：MediaPoint 只存 video_item_id 快照，走子查询。"""
    return [
        MediaPoint.video_item_id.in_(
            VideoItem.select(VideoItem.id).where(VideoItem.title.contains(term))
        )
    ]


def _to_point_resource(point: MediaPoint) -> MediaPointResource:
    return MediaPointResource(
        point_id=point.id,
        media_id=point.media_id,
        thumbnail_id=point.thumbnail_id,
        offset_seconds=point.offset_seconds,
        image=ImageResource.from_attributes_model(point.image),
        created_at=point.created_at,
    )


def list_media_points(
    *,
    page: int = 1,
    page_size: int = 20,
    sort: str | None = None,
    kind: MediaPointKind = MediaPointKind.JAV,
    keyword: str | None = None,
    exclude_collection_id: int | None = None,
    in_collection: bool | None = None,
) -> PageResponse[MediaPointListItemResource]:
    validate_page(page, page_size, error_code="invalid_media_point_filter")
    order_by = resolve_sort(
        sort,
        MEDIA_POINT_SORT_FIELDS,
        default_key="created_at:desc",
        error_code="invalid_media_point_filter",
    )
    kind_filter = None
    number_column = None
    text_condition_builder = None
    if kind == MediaPointKind.JAV:
        kind_filter = MediaPoint.movie_number.is_null(False)
        number_column = MediaPoint.movie_number
    elif kind == MediaPointKind.VIDEO:
        kind_filter = MediaPoint.video_item_id.is_null(False)
        text_condition_builder = _video_title_conditions
    elif kind == MediaPointKind.UNMATCHED:
        kind_filter = (
            MediaPoint.movie_number.is_null(True)
            & MediaPoint.video_item_id.is_null(True)
        )
    else:
        number_column = MediaPoint.movie_number
        text_condition_builder = _video_title_conditions

    points_query = MediaPoint.select(MediaPoint, Image).join(Image)
    if kind_filter is not None:
        points_query = points_query.where(kind_filter)
    for condition in keyword_conditions(
        split_search_terms(keyword, error_code="invalid_media_point_filter"),
        number_column=number_column,
        text_condition_builder=text_condition_builder,
    ):
        points_query = points_query.where(condition)
    if exclude_collection_id is not None:
        points_query = points_query.where(
            MediaPoint.id.not_in(
                MomentCollectionItem.select(MomentCollectionItem.point).where(
                    MomentCollectionItem.collection == exclude_collection_id
                )
            )
        )
    if in_collection is True:
        points_query = points_query.where(
            MediaPoint.id.in_(
                MomentCollectionItem.select(MomentCollectionItem.point)
            )
        )
    elif in_collection is False:
        points_query = points_query.where(
            MediaPoint.id.not_in(
                MomentCollectionItem.select(MomentCollectionItem.point)
            )
        )

    total = points_query.count()
    points = list(
        points_query.order_by(*order_by).offset((page - 1) * page_size).limit(page_size)
    )
    items = [
        MediaPointListItemResource(
            point_id=point.id,
            media_id=point.media_id,
            movie_number=point.movie_number,
            video_item_id=point.video_item_id,
            thumbnail_id=point.thumbnail_id,
            offset_seconds=point.offset_seconds,
            image=ImageResource.from_attributes_model(point.image),
            created_at=point.created_at,
        )
        for point in points
    ]
    return PageResponse[MediaPointListItemResource](
        items=items,
        page=page,
        page_size=page_size,
        total=total,
    )


def list_points(media_id: int) -> list[MediaPointResource]:
    require_by_id(Media, media_id, "media", error_message="Media not found")
    points = (
        MediaPoint.select(MediaPoint, Image)
        .join(Image)
        .where(MediaPoint.media == media_id)
        .order_by(MediaPoint.id)
    )
    return [_to_point_resource(point) for point in points]


def create_point(
    media_id: int,
    payload: MediaPointCreateRequest,
) -> tuple[MediaPointResource, bool]:
    media = require_by_id(Media, media_id, "media", error_message="Media not found")
    thumbnail = require_record(
        MediaThumbnail,
        MediaThumbnail.id == payload.thumbnail_id,
        MediaThumbnail.media == media,
        error_code="media_thumbnail_not_found",
        error_message="Media thumbnail not found",
        error_details={"media_id": media.id, "thumbnail_id": payload.thumbnail_id},
        query=MediaThumbnail.select(MediaThumbnail),
    )
    with get_database().atomic():
        point = (
            MediaPoint.select()
            .where(MediaPoint.media == media, MediaPoint.thumbnail == thumbnail)
            .order_by(MediaPoint.id)
            .first()
        )
        if point is not None:
            loaded = (
                MediaPoint.select(MediaPoint, Image)
                .join(Image)
                .where(MediaPoint.id == point.id)
                .get()
            )
            return _to_point_resource(loaded), False

        # 时刻钉图是用户资产：拷贝来源缩略图字节为自有副本，之后与缩略图生命周期解绑，
        # 来源媒体重置/重生成缩略图都不会影响已钉下的时刻。
        try:
            image_bytes = read_image_bytes(thumbnail.image.origin)
        except FileNotFoundError as exc:
            raise ApiError(
                500, "thumbnail_image_missing", "缩略图文件缺失，无法创建时刻"
            ) from exc
        relative_path = media_point_image_relative_path(f"{uuid4().hex}.webp").as_posix()
        write_image_file(relative_path, image_bytes)
        try:
            image = Image.create(origin=relative_path)
            point = MediaPoint.create(
                media=media,
                thumbnail=thumbnail,
                image=image,
                movie_number=media.movie_number,
                video_item_id=media.video_item_id,
                offset_seconds=thumbnail.offset,
            )
            loaded = (
                MediaPoint.select(MediaPoint, Image)
                .join(Image)
                .where(MediaPoint.id == point.id)
                .get()
            )
        except Exception:
            delete_image_file(relative_path)
            raise
    return _to_point_resource(loaded), True


def delete_point_by_id(point_id: int) -> None:
    with get_database().atomic():
        point = require_by_id(MediaPoint, point_id, "media_point")
        image = point.image
        point.delete_instance()
        obsolete_paths = image_cleanup_service.delete_image_record_if_unused(image)
    image_cleanup_service.delete_obsolete_image_files(obsolete_paths)


__all__ = [
    "create_point",
    "delete_point_by_id",
    "list_media_points",
    "list_points",
]
