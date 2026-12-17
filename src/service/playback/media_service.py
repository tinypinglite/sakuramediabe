"""媒体列表、重复/多版本/失效管理、播放进度更新与删除服务。

时刻 CRUD 见 ``media_point_service``；缩略图生成/重置见 ``media_thumbnail_service``。
"""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import nullcontext
from typing import Literal

import peewee
from loguru import logger

from src.common.errors import ApiError
from src.common.runtime_time import utc_now_for_db
from src.config.optional_services import image_search_enabled
from src.model import (
    LIBRARY_MODE_EXTERNAL_SCAN,
    Actor,
    Image,
    Media,
    MediaLibrary,
    MediaProgress,
    MediaThumbnail,
    Movie,
    MovieActor,
    MovieTag,
    Tag,
    VideoItem,
    get_database,
)
from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_REGISTRY,
    ProviderOperationError,
    ProviderUnavailableError,
)
from src.schema.catalog.actors import ImageResource
from src.schema.common.pagination import PageResponse
from src.schema.playback.media import (
    DuplicateMediaGroupResource,
    DuplicateMediaListItemResource,
    InvalidMediaResource,
    MediaListItemResource,
    MediaPointKind,
    MediaProgressResource,
    MediaProgressUpdateRequest,
    MediaThumbnailGenerationState,
    MediaThumbnailResource,
    MultiVersionMovieResource,
)
from src.service.catalog import image_cleanup_service

# 直接从子模块导入，避免与 collections/__init__ 的反向初始化顺序纠缠。
from src.service.collections import playlist_service
from src.service.discovery import get_qdrant_thumbnail_store
from src.service.helpers import (
    normalized_number_contains,
    paginate,
    require_by_id,
    require_movie_by_number,
    resolve_sort_expression,
    validate_page,
    with_movie_card_relations,
)
from src.service.playback import (
    media_state_migration_service,
    media_tag_service,
    media_thumbnail_storage,
)
from src.service.playback.operation_locks import (
    MEDIA_LOCK,
    MOVIE_MEDIA_LOCK,
    media_operation_lock,
)
from src.service.playback.provider_helpers import media_handle_for, provider_error

MEDIA_LIST_SORT_FIELD_MAP = {
    "file_size_bytes": Media.file_size_bytes,
    "heat": Movie.heat,
}
# 非 JAV 视频没有关联 Movie，heat 恒为空，需要排在末尾（不受排序方向影响）。
MEDIA_LIST_NULLABLE_SORT_FIELDS = {"heat"}


def _media_owner_display(
    media: Media,
) -> tuple[
    Literal["jav", "video", "unmatched"],
    str | None,
    int | None,
    str | None,
    ImageResource | None,
    ImageResource | None,
    int | None,
]:
    """按归属提取媒体展示字段：JAV 走影片封面与热度，非 JAV 回退 VideoItem，未匹配走预览图。"""
    if media.movie_number:
        movie = media.movie
        return (
            "jav",
            movie.movie_number,
            None,
            movie.title,
            ImageResource.from_attributes_model(movie.cover_image)
            if movie.cover_image_id is not None
            else None,
            ImageResource.from_attributes_model(movie.thin_cover_image)
            if movie.thin_cover_image_id is not None
            else None,
            movie.heat,
        )
    if media.video_item_id:
        video_item = media.video_item
        return (
            "video",
            None,
            media.video_item_id,
            video_item.title if video_item is not None else None,
            ImageResource.from_attributes_model(video_item.cover_image)
            if video_item is not None and video_item.cover_image_id is not None
            else None,
            None,
            None,
        )
    preview = media.preview_image if media.preview_image_id is not None else None
    return (
        "unmatched",
        None,
        None,
        media.file_name or None,
        ImageResource.from_attributes_model(preview) if preview is not None else None,
        None,
        None,
    )


def _to_media_list_item_resources(media_rows: Sequence[Media]) -> list[MediaListItemResource]:
    from src.service.videos import video_item_service

    tags_by_media_id = media_tag_service.list_briefs_by_media_ids(
        [media.id for media in media_rows]
    )
    collections_by_video_id = video_item_service.collections_by_video_id(
        [media.video_item_id for media in media_rows if media.video_item_id is not None]
    )
    resources: list[MediaListItemResource] = []
    for media in media_rows:
        kind, movie_number, video_item_id, title, cover_image, thin_cover_image, heat = (
            _media_owner_display(media)
        )
        resources.append(
            MediaListItemResource(
                id=media.id,
                kind=kind,
                movie_number=movie_number,
                video_item_id=video_item_id,
                title=title,
                cover_image=cover_image,
                thin_cover_image=thin_cover_image,
                library_id=media.library_id,
                library_name=media.library.name,
                library_mode=media.library.library_mode,
                relative_path=media.relative_path,
                match_status=media.match_status,
                file_name=media.file_name,
                file_size_bytes=media.file_size_bytes,
                duration_seconds=media.duration_seconds,
                resolution=media.resolution,
                video_info=media.video_info,
                valid=media.valid,
                thumbnail_generation_state=media.thumbnail_generation_state,
                thumbnail_last_error_code=media.thumbnail_last_error_code,
                heat=heat,
                collections=collections_by_video_id.get(media.video_item_id, []),
                tags=tags_by_media_id.get(media.id, []),
                is_media_tags_manually_managed=media.is_media_tags_manually_managed,
                created_at=media.created_at,
                updated_at=media.updated_at,
            )
        )
    return resources


def _media_list_query():
    # 非 JAV 媒体没有 movie，Movie 改为 LEFT OUTER，并补 VideoItem 兜底标题/封面。
    base_query = Media.select(Media, Movie, VideoItem).join(
        Movie,
        peewee.JOIN.LEFT_OUTER,
        on=(Media.movie == Movie.movie_number),
    )
    base_query, _thin_cover_alias = with_movie_card_relations(base_query)
    video_cover_alias = Image.alias()
    preview_image_alias = Image.alias()
    return (
        base_query.select_extend(MediaLibrary, video_cover_alias, preview_image_alias)
        .switch(Media)
        .join(VideoItem, peewee.JOIN.LEFT_OUTER)
        .join(
            video_cover_alias,
            peewee.JOIN.LEFT_OUTER,
            on=(VideoItem.cover_image == video_cover_alias.id),
            attr="cover_image",
        )
        .switch(Media)
        .join(
            preview_image_alias,
            peewee.JOIN.LEFT_OUTER,
            on=(Media.preview_image == preview_image_alias.id),
            attr="preview_image",
        )
        .switch(Media)
        .join(MediaLibrary, peewee.JOIN.LEFT_OUTER)
    )


def list_media(
    *,
    kind: MediaPointKind = MediaPointKind.ALL,
    library_id: int | None = None,
    actor_ids: list[int] | None = None,
    search: str | None = None,
    thumbnail_generation_state: MediaThumbnailGenerationState | None = None,
    sort: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> PageResponse[MediaListItemResource]:
    """跨 JAV 与 videos 域分页列出媒体，支持归属/库/女优/文件名筛选与排序。"""
    validate_page(page, page_size, error_code="invalid_media_filter")
    base_query = _media_list_query()

    if kind == MediaPointKind.JAV:
        base_query = base_query.where(Media.movie.is_null(False))
    elif kind == MediaPointKind.VIDEO:
        base_query = base_query.where(Media.video_item.is_null(False))
    elif kind == MediaPointKind.UNMATCHED:
        base_query = base_query.where(
            Media.match_status.in_(
                (Media.MATCH_STATUS_UNMATCHED, Media.MATCH_STATUS_IGNORED)
            )
        )
    if library_id is not None:
        base_query = base_query.where(Media.library == library_id)
    if actor_ids is not None:
        # 子查询内联墓碑解析，避免每个 actor_id 一次额外查询，也避免 JOIN 造成重复行。
        canonical_actor_ids = Actor.select(
            peewee.fn.COALESCE(Actor.merged_into, Actor.id)
        ).where(Actor.id.in_(actor_ids))
        actor_movie_ids = MovieActor.select(MovieActor.movie).where(
            MovieActor.actor.in_(canonical_actor_ids)
        )
        movie_numbers = Movie.select(Movie.movie_number).where(Movie.id.in_(actor_movie_ids))
        base_query = base_query.where(Media.movie.in_(movie_numbers))
    normalized_search = (search or "").strip()
    if normalized_search:
        base_query = base_query.where(Media.file_name.contains(normalized_search))
    if thumbnail_generation_state is not None:
        base_query = base_query.where(
            Media.thumbnail_generation_state == thumbnail_generation_state.value
        )

    total = base_query.count()
    order_by = resolve_sort_expression(
        sort,
        MEDIA_LIST_SORT_FIELD_MAP,
        error_code="invalid_media_filter",
        nullable_fields=MEDIA_LIST_NULLABLE_SORT_FIELDS,
        tie_breaker=Media.id,
        default=[Media.created_at.desc(), Media.id.desc()],
    )
    rows = list(
        base_query.order_by(*order_by).offset((page - 1) * page_size).limit(page_size)
    )
    return PageResponse[MediaListItemResource](
        items=_to_media_list_item_resources(rows),
        page=page,
        page_size=page_size,
        total=total,
    )


def list_multi_version_movies(
    *,
    page: int = 1,
    page_size: int = 20,
    include_vr: bool = False,
    include_fc2: bool = False,
    include_processed: bool = False,
) -> PageResponse[MultiVersionMovieResource]:
    validate_page(page, page_size, error_code="invalid_media_filter")
    current_snapshot = peewee.fn.STRING_AGG(Media.id.cast("text"), ",").order_by(
        Media.id.asc()
    )
    stored_snapshot = peewee.fn.COALESCE(Movie.multi_version_processed_snapshot, "")
    having = [peewee.fn.COUNT(Media.id) > 1]
    if not include_processed:
        having.append(stored_snapshot != current_snapshot)
    groups = (
        Media.select(
            Media.movie,
            Movie.multi_version_processed_snapshot,
            current_snapshot.alias("current_snapshot"),
        )
        .join(Movie, on=(Media.movie == Movie.movie_number))
        .where(Media.movie.is_null(False))
        .group_by(Media.movie, Movie.multi_version_processed_snapshot)
        .having(*having)
    )
    if not include_vr:
        vr_tagged_movies = (
            Movie.select(Movie.movie_number)
            .join(MovieTag)
            .join(Tag)
            .where(peewee.fn.LOWER(Tag.name) == "vr")
        )
        groups = groups.where(
            ~(Media.movie.contains("VR") | Media.movie.in_(vr_tagged_movies))
        )
    if not include_fc2:
        groups = groups.where(~Media.movie.startswith("FC2"))
    total = groups.count()
    page_groups = list(
        groups.order_by(peewee.fn.MAX(Media.updated_at).desc(), Media.movie.asc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .tuples()
    )
    movie_numbers = [number for number, _, _ in page_groups]
    processed_by_movie = {
        number: stored is not None and stored == current
        for number, stored, current in page_groups
    }
    media_by_movie: dict[str, list[MediaListItemResource]] = {
        number: [] for number in movie_numbers
    }
    if movie_numbers:
        rows = (
            _media_list_query()
            .where(Media.movie.in_(movie_numbers))
            .order_by(Media.created_at.asc(), Media.id.asc())
        )
        media_items = _to_media_list_item_resources(rows)
        for media, item in zip(rows, media_items, strict=True):
            media_by_movie[media.movie_number].append(item)
    return PageResponse[MultiVersionMovieResource](
        items=[
            MultiVersionMovieResource(
                movie_number=number,
                media_count=len(items),
                media_items=items,
                is_processed=processed_by_movie[number],
            )
            for number, items in media_by_movie.items()
            if len(items) > 1
        ],
        page=page,
        page_size=page_size,
        total=total,
    )


def mark_multi_version_processed(movie_number: str, media_ids: Sequence[int]) -> None:
    movie = require_movie_by_number(movie_number)
    current_ids = [
        media_id
        for (media_id,) in Media.select(Media.id)
        .where(Media.movie == movie.movie_number)
        .order_by(Media.id.asc())
        .tuples()
    ]
    if len(current_ids) < 2 or sorted(media_ids) != current_ids:
        raise ApiError(409, "multi_version_changed", "影片版本已变化，请刷新后重试")
    snapshot = ",".join(str(media_id) for media_id in current_ids)
    Movie.update(multi_version_processed_snapshot=snapshot).where(Movie.id == movie.id).execute()


def clear_multi_version_processed(movie_number: str) -> None:
    movie = require_movie_by_number(movie_number)
    Movie.update(multi_version_processed_snapshot=None).where(Movie.id == movie.id).execute()


def list_duplicate_media_groups(
    *,
    kind: Literal["jav", "video"],
    page: int = 1,
    page_size: int = 20,
) -> PageResponse[DuplicateMediaGroupResource]:
    """跨媒体库按文件指纹列出同一类型的重复媒体。"""
    validate_page(page, page_size, error_code="invalid_media_filter")
    kind_filter = (
        Media.movie.is_null(False) if kind == "jav" else Media.video_item.is_null(False)
    )
    duplicate_hashes_query = (
        Media.select(Media.file_hash)
        .where(kind_filter, Media.file_hash.is_null(False), Media.file_hash != "")
        .group_by(Media.file_hash)
        .having(peewee.fn.COUNT(Media.id) > 1)
    )
    total = duplicate_hashes_query.count()
    page_hashes = [
        file_hash
        for (file_hash,) in (
            duplicate_hashes_query.order_by(
                peewee.fn.MAX(Media.updated_at).desc(),
                Media.file_hash.asc(),
            )
            .offset((page - 1) * page_size)
            .limit(page_size)
            .tuples()
        )
    ]
    if not page_hashes:
        return PageResponse[DuplicateMediaGroupResource](
            items=[], page=page, page_size=page_size, total=total
        )

    media_by_hash: dict[str, list[DuplicateMediaListItemResource]] = {
        file_hash: [] for file_hash in page_hashes
    }
    media_rows = list(
        _media_list_query()
        .where(kind_filter, Media.file_hash.in_(page_hashes))
        .order_by(Media.file_hash.asc(), Media.created_at.asc(), Media.id.asc())
    )
    media_items = _to_media_list_item_resources(media_rows)
    for media, item in zip(media_rows, media_items, strict=True):
        media_by_hash[media.file_hash].append(item)
    return PageResponse[DuplicateMediaGroupResource](
        items=[
            DuplicateMediaGroupResource(
                kind=kind,
                media_count=len(media_by_hash[file_hash]),
                media_items=media_by_hash[file_hash],
            )
            for file_hash in page_hashes
        ],
        page=page,
        page_size=page_size,
        total=total,
    )


def update_progress(media_id: int, payload: MediaProgressUpdateRequest) -> MediaProgressResource:
    media = require_by_id(Media, media_id, "media", error_message="Media not found")
    watched_at = utc_now_for_db()
    progress = MediaProgress.get_or_none(MediaProgress.media == media)
    if progress is None:
        progress = MediaProgress.create(
            media=media,
            position_seconds=payload.position_seconds,
            last_watched_at=watched_at,
            created_at=watched_at,
            updated_at=watched_at,
        )
    else:
        progress.position_seconds = payload.position_seconds
        progress.last_watched_at = watched_at
        progress.updated_at = watched_at
        progress.save()

    # 最近播放列表是 JAV 影片维度的能力，非 JAV 媒体跳过维护。
    if media.movie_number:
        playlist_service.touch_recently_played(media.movie)
    return MediaProgressResource(
        media_id=media.id,
        last_position_seconds=progress.position_seconds,
        last_watched_at=progress.last_watched_at,
    )


def _delete_media_record(
    media: Media,
    *,
    movie_id: int | None,
    migration_excluded_media_ids: frozenset[int],
) -> None:
    # 已巡检确认远端无对象的媒体不再要求 provider 可达；
    # 外部扫描库严格只读，删除索引记录绝不调用 storage.delete_media 删除外部原片。
    if media.valid and media.library.library_mode != LIBRARY_MODE_EXTERNAL_SCAN:
        media_handle = media_handle_for(media)
        try:
            storage = MEDIA_PROVIDER_REGISTRY.storage_for(media_handle.library)
            storage.delete_media(media=media_handle)
        except ProviderUnavailableError as exc:
            raise ApiError(503, "provider_not_installed", "媒体提供方未安装") from exc
        except ProviderOperationError as exc:
            if exc.code != "source_not_found":
                raise provider_error(exc, include_details=False) from exc

    thumbnail_image_ids = [
        image_id
        for (image_id,) in MediaThumbnail.select(MediaThumbnail.image_id)
        .where(MediaThumbnail.media == media)
        .tuples()
    ]
    preview_image_id = media.preview_image_id
    obsolete_image_paths: set[str] = set()
    migration_result: media_state_migration_service.MediaStateMigrationResult | None = None

    with get_database().atomic():
        media_thumbnail_storage.archive_media_thumbnails(media)
        if movie_id is not None:
            target = media_state_migration_service.resolve_target_media(
                media,
                excluded_media_ids=migration_excluded_media_ids,
            )
            if target is not None:
                migration_result = media_state_migration_service.migrate_media_state(
                    media, target
                )
                obsolete_image_paths |= migration_result.obsolete_image_paths

        Media.delete().where(Media.id == media.id).execute()
        if (
            movie_id is not None
            and not Media.select(Media.id).where(Media.movie == media.movie_number).exists()
        ):
            from src.service.catalog import movie_subscription_service

            movie_subscription_service.reset_search_state(
                [movie_id], media_replacement=True
            )

        orphan_image_ids: set[int] = set(thumbnail_image_ids)
        if preview_image_id is not None:
            orphan_image_ids.add(preview_image_id)

        if orphan_image_ids:
            for image in Image.select().where(Image.id.in_(orphan_image_ids)):
                obsolete_image_paths |= image_cleanup_service.delete_image_record_if_unused(image)

    image_cleanup_service.delete_obsolete_image_files(obsolete_image_paths)

    if migration_result is not None:
        logger.info(
            "Media state migrated source_media_id={} target_media_id={} "
            "progress={} points={} merged={} skipped={}",
            media.id,
            migration_result.target_media_id,
            migration_result.progress_migrated,
            migration_result.points_migrated,
            migration_result.points_merged,
            migration_result.points_skipped_out_of_range,
        )

    if media.movie_number and image_search_enabled():
        try:
            get_qdrant_thumbnail_store().delete_by_media_id(media.id)
        except Exception as exc:
            logger.warning("Delete media vectors failed media_id={} detail={}", media.id, exc)


def delete_media(
    media_id: int,
    *,
    sync_video_member: bool = True,
    migration_excluded_media_ids: frozenset[int] = frozenset(),
) -> None:
    video_item_id_to_delete: int | None = None
    with media_operation_lock(MEDIA_LOCK, media_id):
        media = require_by_id(Media, media_id, "media", error_message="Media not found")
        # 非 JAV 视频条目与媒体一一对应：先退出单条媒体锁再交由 video_item_service
        # 统一删除关联媒体与条目，既保留并发锁检查又避免重入递归。
        if sync_video_member and media.video_item_id is not None:
            video_item_id_to_delete = media.video_item_id
        else:
            movie_id = media.movie.id if media.movie_number else None
            movie_lock = (
                media_operation_lock(MOVIE_MEDIA_LOCK, movie_id)
                if movie_id is not None
                else nullcontext()
            )
            with movie_lock:
                _delete_media_record(
                    media,
                    movie_id=movie_id,
                    migration_excluded_media_ids=migration_excluded_media_ids,
                )

    if video_item_id_to_delete is not None:
        from src.service.videos import video_item_service

        video_item_service.delete_video(video_item_id_to_delete)


def list_thumbnails(media_id: int) -> list[MediaThumbnailResource]:
    require_by_id(Media, media_id, "media", error_message="Media not found")
    return media_thumbnail_storage.list_media_thumbnails(media_id)


def _to_invalid_media_resource(media: Media) -> InvalidMediaResource:
    _kind, movie_number, video_item_id, title, cover_image, thin_cover_image, _heat = (
        _media_owner_display(media)
    )
    return InvalidMediaResource(
        id=media.id,
        movie_number=movie_number,
        video_item_id=video_item_id,
        movie_title=title,
        cover_image=cover_image,
        thin_cover_image=thin_cover_image,
        file_name=media.file_name,
        library_id=media.library_id,
        library_name=media.library.name,
        file_size_bytes=media.file_size_bytes,
        updated_at=media.updated_at,
    )


def list_invalid_media(
    *,
    page: int = 1,
    page_size: int = 20,
    search: str | None = None,
) -> PageResponse[InvalidMediaResource]:
    validate_page(page, page_size, error_code="invalid_media_filter")
    base_query = _media_list_query().where(Media.valid == False)
    normalized = (search or "").strip()
    if normalized:
        search_condition = (
            (Movie.title.contains(normalized))
            | (VideoItem.title.contains(normalized))
            | (Media.file_name.contains(normalized))
        )
        number_condition = normalized_number_contains(
            Movie.movie_number, normalized
        )
        if number_condition is not None:
            search_condition = number_condition | search_condition
        base_query = base_query.where(search_condition)
    return paginate(
        base_query.order_by(Media.updated_at.desc(), Media.id.desc()),
        page,
        page_size,
        error_code="invalid_media_filter",
        item_mapper=_to_invalid_media_resource,
        response_model=PageResponse[InvalidMediaResource],
    )


__all__ = [
    "MEDIA_LIST_NULLABLE_SORT_FIELDS",
    "MEDIA_LIST_SORT_FIELD_MAP",
    "clear_multi_version_processed",
    "delete_media",
    "list_duplicate_media_groups",
    "list_invalid_media",
    "list_media",
    "list_multi_version_movies",
    "list_thumbnails",
    "mark_multi_version_processed",
    "update_progress",
]
