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
    VideoCollection,
    VideoCollectionItem,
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
from src.schema.videos.items import VideoCollectionRef
from src.service.catalog.image_cleanup_service import ImageCleanupService

# 直接从子模块导入，避免与 collections/__init__ 的反向初始化顺序纠缠。
from src.service.collections.playlist_service import PlaylistService
from src.service.discovery import get_qdrant_thumbnail_store
from src.service.helpers import (
    paginate,
    require_by_id,
    resolve_sort_expression,
    validate_page,
    with_movie_card_relations,
)
from src.service.playback.media_state_migration_service import (
    MediaStateMigrationResult,
    MediaStateMigrationService,
)
from src.service.playback.media_tag_service import MediaTagService
from src.service.playback.media_thumbnail_service import MediaThumbnailService
from src.service.playback.media_thumbnail_storage import ThumbnailAdoptionService
from src.service.playback.operation_locks import (
    MEDIA_LOCK,
    MOVIE_MEDIA_LOCK,
    media_operation_lock,
)
from src.service.playback.provider_helpers import media_handle_for, provider_error


class MediaService:
    MEDIA_LIST_SORT_FIELD_MAP = {
        "file_size_bytes": Media.file_size_bytes,
        "heat": Movie.heat,
    }
    # 非 JAV 视频没有关联 Movie，heat 恒为空，需要排在末尾（不受排序方向影响）。
    MEDIA_LIST_NULLABLE_SORT_FIELDS = {"heat"}

    @staticmethod
    def _require_media(media_id: int) -> Media:
        return require_by_id(Media, media_id, "media", error_message="Media not found")

    @staticmethod
    def _media_kind_filter(kind: MediaPointKind):
        if kind == MediaPointKind.JAV:
            return Media.movie.is_null(False)
        if kind == MediaPointKind.VIDEO:
            return Media.video_item.is_null(False)
        return None

    @classmethod
    def _build_media_list_sort(cls, sort: str | None) -> Sequence:
        """解析 ``field:direction`` 排序表达式，默认按入库时间倒序。"""
        return resolve_sort_expression(
            sort,
            cls.MEDIA_LIST_SORT_FIELD_MAP,
            error_code="invalid_media_filter",
            nullable_fields=cls.MEDIA_LIST_NULLABLE_SORT_FIELDS,
            tie_breaker=Media.id,
            default=[Media.created_at.desc(), Media.id.desc()],
        )

    @staticmethod
    def _media_owner_display(
        media: Media,
    ) -> tuple[
        Literal["jav", "video"],
        str | None,
        int | None,
        str | None,
        ImageResource | None,
        ImageResource | None,
        int | None,
    ]:
        """按归属提取媒体展示字段：JAV 走影片封面与热度，非 JAV 回退 VideoItem。"""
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
        video_item = media.video_item if media.video_item_id else None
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

    @classmethod
    def _to_media_list_item_resource(
        cls,
        media: Media,
        tags=None,
        collections=None,
    ) -> MediaListItemResource:
        kind, movie_number, video_item_id, title, cover_image, thin_cover_image, heat = (
            cls._media_owner_display(media)
        )
        return MediaListItemResource(
            id=media.id,
            kind=kind,
            movie_number=movie_number,
            video_item_id=video_item_id,
            title=title,
            cover_image=cover_image,
            thin_cover_image=thin_cover_image,
            library_id=media.library_id,
            library_name=media.library.name if media.library_id is not None else None,
            file_name=media.file_name,
            file_size_bytes=media.file_size_bytes,
            duration_seconds=media.duration_seconds,
            resolution=media.resolution,
            video_info=media.video_info,
            valid=media.valid,
            thumbnail_generation_state=media.thumbnail_generation_state,
            thumbnail_last_error_code=media.thumbnail_last_error_code,
            heat=heat,
            collections=collections or [],
            tags=tags or [],
            is_media_tags_manually_managed=media.is_media_tags_manually_managed,
            created_at=media.created_at,
            updated_at=media.updated_at,
        )

    @classmethod
    def _to_media_list_item_resources(
        cls,
        media_rows: Sequence[Media],
    ) -> list[MediaListItemResource]:
        tags_by_media_id = MediaTagService.list_briefs_by_media_ids(
            [media.id for media in media_rows]
        )
        collections_by_video_id = cls._collections_by_video_id(
            [media.video_item_id for media in media_rows if media.video_item_id is not None]
        )
        return [
            cls._to_media_list_item_resource(
                media,
                tags_by_media_id.get(media.id, []),
                collections_by_video_id.get(media.video_item_id, []),
            )
            for media in media_rows
        ]

    @staticmethod
    def _collections_by_video_id(
        video_ids: Sequence[int],
    ) -> dict[int, list[VideoCollectionRef]]:
        if not video_ids:
            return {}
        collections_by_video_id: dict[int, list[VideoCollectionRef]] = {}
        collection_rows = (
            VideoCollectionItem.select(
                VideoCollectionItem.video_item,
                VideoCollection.id,
                VideoCollection.name,
            )
            .join(VideoCollection, on=(VideoCollectionItem.collection == VideoCollection.id))
            .where(VideoCollectionItem.video_item.in_(video_ids))
            .order_by(VideoCollection.name.asc(), VideoCollection.id.asc())
        )
        for collection_row in collection_rows:
            collections_by_video_id.setdefault(collection_row.video_item_id, []).append(
                VideoCollectionRef(
                    id=collection_row.collection.id,
                    name=collection_row.collection.name,
                )
            )
        return collections_by_video_id

    @staticmethod
    def _media_list_query():
        # 非 JAV 媒体没有 movie，Movie 改为 LEFT OUTER，并补 VideoItem 兜底标题/封面。
        base_query = Media.select(Media, Movie, VideoItem).join(
            Movie,
            peewee.JOIN.LEFT_OUTER,
            on=(Media.movie == Movie.movie_number),
        )
        base_query, _thin_cover_alias = with_movie_card_relations(base_query)
        video_cover_alias = Image.alias()
        return (
            base_query.select_extend(MediaLibrary, video_cover_alias)
            .switch(Media)
            .join(VideoItem, peewee.JOIN.LEFT_OUTER)
            .join(
                video_cover_alias,
                peewee.JOIN.LEFT_OUTER,
                on=(VideoItem.cover_image == video_cover_alias.id),
                attr="cover_image",
            )
            .switch(Media)
            .join(MediaLibrary, peewee.JOIN.LEFT_OUTER)
        )

    @classmethod
    def list_media(
        cls,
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
        base_query = cls._media_list_query()

        kind_filter = cls._media_kind_filter(kind)
        if kind_filter is not None:
            base_query = base_query.where(kind_filter)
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
            movie_numbers = Movie.select(Movie.movie_number).where(
                Movie.id.in_(actor_movie_ids)
            )
            base_query = base_query.where(Media.movie.in_(movie_numbers))
        normalized_search = (search or "").strip()
        if normalized_search:
            base_query = base_query.where(Media.file_name.contains(normalized_search))
        if thumbnail_generation_state is not None:
            base_query = base_query.where(
                Media.thumbnail_generation_state == thumbnail_generation_state.value
            )

        total = base_query.count()
        order_by = cls._build_media_list_sort(sort)
        rows = list(
            base_query.order_by(*order_by).offset((page - 1) * page_size).limit(page_size)
        )
        items = cls._to_media_list_item_resources(rows)
        return PageResponse[MediaListItemResource](
            items=items, page=page, page_size=page_size, total=total
        )

    @classmethod
    def list_multi_version_movies(
        cls,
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
                cls._media_list_query()
                .where(Media.movie.in_(movie_numbers))
                .order_by(Media.created_at.asc(), Media.id.asc())
            )
            media_items = cls._to_media_list_item_resources(rows)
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

    @staticmethod
    def _multi_version_snapshot(media_ids: Sequence[int]) -> str:
        return ",".join(str(media_id) for media_id in sorted(media_ids))

    @classmethod
    def mark_multi_version_processed(
        cls, movie_number: str, media_ids: Sequence[int]
    ) -> None:
        movie = Movie.get_or_none(Movie.movie_number == movie_number)
        if movie is None:
            raise ApiError(404, "movie_not_found", "影片不存在")
        current_ids = [
            media_id
            for (media_id,) in Media.select(Media.id)
            .where(Media.movie == movie_number)
            .order_by(Media.id.asc())
            .tuples()
        ]
        if len(current_ids) < 2 or sorted(media_ids) != current_ids:
            raise ApiError(409, "multi_version_changed", "影片版本已变化，请刷新后重试")
        Movie.update(
            multi_version_processed_snapshot=cls._multi_version_snapshot(current_ids)
        ).where(Movie.id == movie.id).execute()

    @staticmethod
    def clear_multi_version_processed(movie_number: str) -> None:
        movie = Movie.get_or_none(Movie.movie_number == movie_number)
        if movie is None:
            raise ApiError(404, "movie_not_found", "影片不存在")
        Movie.update(multi_version_processed_snapshot=None).where(
            Movie.id == movie.id
        ).execute()

    @classmethod
    def list_duplicate_media_groups(
        cls,
        *,
        kind: Literal["jav", "video"],
        page: int = 1,
        page_size: int = 20,
    ) -> PageResponse[DuplicateMediaGroupResource]:
        """跨媒体库按文件指纹列出同一类型的重复媒体。"""
        validate_page(page, page_size, error_code="invalid_media_filter")
        kind_filter = (
            Media.movie.is_null(False)
            if kind == "jav"
            else Media.video_item.is_null(False)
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
            cls._media_list_query()
            .where(kind_filter, Media.file_hash.in_(page_hashes))
            .order_by(Media.file_hash.asc(), Media.created_at.asc(), Media.id.asc())
        )
        media_items = cls._to_media_list_item_resources(media_rows)
        for media, item in zip(media_rows, media_items, strict=True):
            media_by_hash[media.file_hash].append(
                DuplicateMediaListItemResource(**item.model_dump())
            )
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

    @classmethod
    def update_progress(
        cls,
        media_id: int,
        payload: MediaProgressUpdateRequest,
    ) -> MediaProgressResource:
        media = cls._require_media(media_id)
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
            PlaylistService.touch_recently_played(media.movie)
        return MediaProgressResource(
            media_id=media.id,
            last_position_seconds=progress.position_seconds,
            last_watched_at=progress.last_watched_at,
        )

    @classmethod
    def delete_media(
        cls,
        media_id: int,
        *,
        sync_video_member: bool = True,
        migration_excluded_media_ids: frozenset[int] = frozenset(),
    ) -> None:
        video_item_id_to_delete: int | None = None
        with media_operation_lock(MEDIA_LOCK, media_id):
            media = cls._require_media(media_id)
            # 非 JAV 视频条目与媒体一一对应：先退出单条媒体锁再交由 VideoItemService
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
                    cls._delete_media_record(
                        media,
                        movie_id=movie_id,
                        migration_excluded_media_ids=migration_excluded_media_ids,
                    )

        if video_item_id_to_delete is not None:
            from src.service.videos.video_item_service import VideoItemService

            VideoItemService.delete_video(video_item_id_to_delete)

    @staticmethod
    def _collect_unused_image_paths(image_ids: Sequence[int]) -> set[str]:
        if not image_ids:
            return set()
        obsolete_paths: set[str] = set()
        for image in Image.select().where(Image.id.in_(image_ids)):
            obsolete_paths |= ImageCleanupService.delete_image_record_if_unused(image)
        return obsolete_paths

    @staticmethod
    def _delete_media_vectors_best_effort(media: Media) -> None:
        if not media.movie_number or not image_search_enabled():
            return
        try:
            get_qdrant_thumbnail_store().delete_by_media_id(media.id)
        except Exception as exc:
            logger.warning("Delete media vectors failed media_id={} detail={}", media.id, exc)

    @classmethod
    def _delete_media_record(
        cls,
        media: Media,
        *,
        movie_id: int | None,
        migration_excluded_media_ids: frozenset[int],
    ) -> None:
        # 已巡检确认远端无对象的媒体不再要求 provider 可达：插件缺失或鉴权失败时
        # 也允许清理本地记录，否则死库记录永远删不掉。
        if media.valid:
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
        obsolete_image_paths: set[str] = set()
        migration_result: MediaStateMigrationResult | None = None

        with get_database().atomic():
            ThumbnailAdoptionService.archive_media_thumbnails(media)
            if movie_id is not None:
                Movie.select(Movie.id).where(Movie.id == movie_id).for_update().get()
                target = MediaStateMigrationService.resolve_target_media(
                    media,
                    excluded_media_ids=migration_excluded_media_ids,
                )
                if target is not None:
                    migration_result = MediaStateMigrationService.migrate(media, target)
                    obsolete_image_paths |= migration_result.obsolete_image_paths

            Media.delete().where(Media.id == media.id).execute()
            if movie_id is not None and not Media.select(Media.id).where(
                Media.movie == media.movie_number
            ).exists():
                from src.service.catalog.movie_subscription_service import (
                    MovieSubscriptionSearchStateService,
                )

                MovieSubscriptionSearchStateService.reset(
                    [movie_id], media_replacement=True
                )

            obsolete_image_paths |= cls._collect_unused_image_paths(thumbnail_image_ids)

        ImageCleanupService.delete_obsolete_image_files(obsolete_image_paths)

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

        cls._delete_media_vectors_best_effort(media)

    @classmethod
    def list_thumbnails(cls, media_id: int) -> list[MediaThumbnailResource]:
        cls._require_media(media_id)
        return MediaThumbnailService.list_media_thumbnails(media_id)

    @classmethod
    def _to_invalid_media_resource(cls, media: Media) -> InvalidMediaResource:
        _kind, movie_number, video_item_id, title, cover_image, thin_cover_image, _heat = (
            cls._media_owner_display(media)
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
            library_name=media.library.name if media.library_id is not None else None,
            file_size_bytes=media.file_size_bytes,
            updated_at=media.updated_at,
        )

    @classmethod
    def list_invalid_media(
        cls,
        *,
        page: int = 1,
        page_size: int = 20,
        search: str | None = None,
    ) -> PageResponse[InvalidMediaResource]:
        validate_page(page, page_size, error_code="invalid_media_filter")
        base_query = cls._media_list_query().where(Media.valid == False)
        normalized = (search or "").strip()
        if normalized:
            base_query = base_query.where(
                (Movie.movie_number.contains(normalized))
                | (Movie.title.contains(normalized))
                | (VideoItem.title.contains(normalized))
                | (Media.file_name.contains(normalized))
            )
        return paginate(
            base_query.order_by(Media.updated_at.desc(), Media.id.desc()),
            page,
            page_size,
            error_code="invalid_media_filter",
            item_mapper=cls._to_invalid_media_resource,
            response_model=PageResponse[InvalidMediaResource],
        )
