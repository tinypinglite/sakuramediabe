"""视频条目（VideoItem）service：非 JAV 视频的条目增删改查、详情组装与首帧封面生成。"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from uuid import uuid4

from loguru import logger
from peewee import JOIN, Case, fn

from src.common.errors import ApiError
from src.common.image_store import delete_image_file, read_image_bytes, write_image_file
from src.common.media_formats import normalize_media_resolution
from src.common.media_paths import (
    media_image_root_path,
    video_cover_image_relative_path,
)
from src.common.runtime_time import utc_now_for_db
from src.model import (
    Image,
    Media,
    MediaThumbnail,
    VideoCollection,
    VideoCollectionItem,
    VideoItem,
    get_database,
)
from src.schema.catalog.actors import ImageResource
from src.schema.common.pagination import PageResponse
from src.schema.videos.items import (
    VideoCollectionRef,
    VideoItemCreateRequest,
    VideoItemDetailResource,
    VideoItemListItemResource,
    VideoItemUpdateRequest,
)
from src.service.helpers import (
    require_by_id,
    resolve_sort_expression,
    validate_page,
)
from src.service.playback.media_metadata_probe_service import load_pyav
from src.service.playback.media_read_service import list_media_detail_items


class VideoCoverService:
    """非 JAV 视频首帧封面生成：封面为增益项，失败只记日志不阻断导入。"""

    COVER_FILE_NAME = "0.webp"

    @classmethod
    def _cover_path(cls, video_item_id: int) -> Path:
        return (
            media_image_root_path()
            / "videos"
            / str(video_item_id)
            / "cover"
            / cls.COVER_FILE_NAME
        )

    @classmethod
    def generate_cover(cls, video: VideoItem, video_source: Any) -> Image | None:
        """从本地路径或 seekable file-like 读取第 0 帧；失败返回 None。"""
        pyav = load_pyav()
        if pyav is None:
            logger.warning(
                "Video cover skipped because pyav is unavailable video_id={}", video.id
            )
            return None

        if isinstance(video_source, (str, Path)):
            resolved_path = Path(video_source).expanduser().resolve()
            if not resolved_path.exists() or not resolved_path.is_file():
                logger.warning(
                    "Video cover skipped because file missing video_id={} path={}",
                    video.id,
                    str(resolved_path),
                )
                return None
            av_source: Any = str(resolved_path)
            source_label = str(resolved_path)
        else:
            av_source = video_source
            source_label = getattr(video_source, "name", None) or type(video_source).__name__

        cover_path = cls._cover_path(video.id)
        container = None
        try:
            container = pyav.open(av_source)
            if not container.streams.video:
                logger.warning(
                    "Video cover skipped because no video stream video_id={}", video.id
                )
                return None
            stream = container.streams.video[0]
            frame = next(container.decode(stream))
            cover_path.parent.mkdir(parents=True, exist_ok=True)
            frame.to_image().save(cover_path, format="WEBP", quality=80)
        except Exception as exc:
            logger.warning(
                "Video cover generation failed video_id={} source={} detail={}",
                video.id,
                source_label,
                exc,
            )
            return None
        finally:
            if container is not None:
                try:
                    container.close()
                except Exception:
                    pass

        try:
            relative_path = cover_path.relative_to(media_image_root_path()).as_posix()
            with get_database().atomic():
                image = Image.create(origin=relative_path)
                video.cover_image = image
                video.save()
        except Exception as exc:
            logger.warning(
                "Video cover persist failed video_id={} path={} detail={}",
                video.id,
                source_label,
                exc,
            )
            return None
        logger.info(
            "Video cover generated video_id={} relative_path={}", video.id, relative_path
        )
        return image


class VideoItemService:
    @staticmethod
    def _require_video(video_id: int) -> VideoItem:
        return require_by_id(
            VideoItem, video_id, "video_item", error_message="Video item not found"
        )

    @staticmethod
    def parse_resolution(value: str | None) -> tuple[int | None, int | None]:
        """拆 Media.resolution 字符串（形如 "1920x1080"）为 (width, height)。"""
        normalized = normalize_media_resolution(value)
        if normalized is None:
            return (None, None)
        width, height = (int(part) for part in normalized.split("x"))
        return (width, height)

    @staticmethod
    def first_media_alias():
        """构造取「条目第一条有效媒体」的连接素材：每条目 MIN(Media.id) 子查询 + Media 别名。"""
        first_media_id = (
            Media.select(
                Media.video_item.alias("owner_id"),
                fn.MIN(Media.id).alias("first_media_id"),
            )
            .where(Media.valid == True)
            .group_by(Media.video_item)
        )
        return Media.alias(), first_media_id

    @classmethod
    def build_video_order(
        cls,
        sort: str | None,
        *,
        first_media,
        default_sort: str,
        extra_columns: dict | None = None,
        tie_breaker=None,
    ):
        columns = {
            "created_at": VideoItem.created_at,
            "title": VideoItem.title,
            "duration": fn.COALESCE(first_media.duration_seconds, 0),
            "file_size": fn.COALESCE(first_media.file_size_bytes, 0),
        }
        if extra_columns:
            columns.update(extra_columns)
        normalized_sort = (sort or "").strip() or default_sort
        breaker = VideoItem.id if tie_breaker is None else tie_breaker
        return resolve_sort_expression(
            normalized_sort,
            columns,
            error_code="invalid_video_filter",
            tie_breaker=breaker,
        )

    @classmethod
    def _filtered_query(cls, *, query: str | None = None):
        video_query = VideoItem.select(VideoItem)
        if query is not None:
            normalized = query.strip()
            if not normalized:
                raise ApiError(
                    422, "invalid_video_filter", "Invalid video filter", {"query": query}
                )
            video_query = video_query.where(VideoItem.title.contains(normalized))
        return video_query

    @staticmethod
    def media_stats(video_ids: list[int]) -> dict[int, tuple[int, bool]]:
        """批量统计每个视频的媒体数量与是否存在可播放媒体。"""
        if not video_ids:
            return {}
        valid_count = fn.SUM(Case(None, [(Media.valid == True, 1)], 0))
        rows = (
            Media.select(
                Media.video_item,
                fn.COUNT(Media.id).alias("media_count"),
                valid_count.alias("valid_count"),
            )
            .where(Media.video_item.in_(video_ids))
            .group_by(Media.video_item)
        )
        return {row.video_item_id: (row.media_count, bool(row.valid_count)) for row in rows}

    @staticmethod
    def _collections_map(video_ids: list[int]) -> dict[int, list[VideoCollectionRef]]:
        if not video_ids:
            return {}
        rows = (
            VideoCollectionItem.select(
                VideoCollectionItem.video_item,
                VideoCollection.id,
                VideoCollection.name,
            )
            .join(VideoCollection, on=(VideoCollectionItem.collection == VideoCollection.id))
            .where(VideoCollectionItem.video_item.in_(video_ids))
            .order_by(VideoCollection.name.asc(), VideoCollection.id.asc())
        )
        result: dict[int, list[VideoCollectionRef]] = {}
        for row in rows:
            result.setdefault(row.video_item_id, []).append(
                VideoCollectionRef(id=row.collection.id, name=row.collection.name)
            )
        return result

    @classmethod
    def to_list_item(
        cls,
        video: VideoItem,
        media_count: int,
        can_play: bool,
        *,
        duration_seconds: int = 0,
        file_size_bytes: int = 0,
        cover_width: int | None = None,
        cover_height: int | None = None,
        collections: list[VideoCollectionRef] | None = None,
    ) -> VideoItemListItemResource:
        return VideoItemListItemResource(
            id=video.id,
            title=video.title,
            summary=video.summary,
            cover_image=ImageResource.from_attributes_model(video.cover_image)
            if video.cover_image_id is not None
            else None,
            release_date=video.release_date,
            duration_seconds=duration_seconds,
            file_size_bytes=file_size_bytes,
            cover_width=cover_width,
            cover_height=cover_height,
            media_count=media_count,
            can_play=can_play,
            collections=collections or [],
            created_at=video.created_at,
            updated_at=video.updated_at,
        )

    @classmethod
    def list_videos(
        cls,
        *,
        query: str | None = None,
        sort: str | None = None,
        uncollected: bool = False,
        page: int = 1,
        page_size: int = 20,
    ) -> PageResponse[VideoItemListItemResource]:
        validate_page(page, page_size, error_code="invalid_video_filter")
        base_query = cls._filtered_query(query=query)
        if uncollected:
            base_query = base_query.where(
                VideoItem.id.not_in(
                    VideoCollectionItem.select(VideoCollectionItem.video_item)
                )
            )
        total = base_query.count()
        first_media, first_media_id = cls.first_media_alias()
        order_by = cls.build_video_order(
            sort, first_media=first_media, default_sort="created_at:desc"
        )
        videos = list(
            base_query.select_extend(
                Image,
                fn.COALESCE(first_media.duration_seconds, 0).alias("first_duration_seconds"),
                fn.COALESCE(first_media.file_size_bytes, 0).alias("first_file_size_bytes"),
                fn.COALESCE(first_media.resolution, "").alias("first_resolution"),
            )
            .join(Image, JOIN.LEFT_OUTER, on=(VideoItem.cover_image == Image.id))
            .switch(VideoItem)
            .join(first_media_id, JOIN.LEFT_OUTER, on=(first_media_id.c.owner_id == VideoItem.id))
            .join(
                first_media,
                JOIN.LEFT_OUTER,
                on=(first_media.id == first_media_id.c.first_media_id),
            )
            .order_by(*order_by)
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        video_ids = [video.id for video in videos]
        stats = cls.media_stats(video_ids)
        collections_map = cls._collections_map(video_ids)
        items = []
        for video in videos:
            cover_width, cover_height = cls.parse_resolution(video.first_resolution)
            items.append(
                cls.to_list_item(
                    video,
                    *stats.get(video.id, (0, False)),
                    duration_seconds=video.first_duration_seconds,
                    file_size_bytes=video.first_file_size_bytes,
                    cover_width=cover_width,
                    cover_height=cover_height,
                    collections=collections_map.get(video.id, []),
                )
            )
        return PageResponse[VideoItemListItemResource](
            items=items, page=page, page_size=page_size, total=total
        )

    @classmethod
    def get_video_detail(cls, video_id: int) -> VideoItemDetailResource:
        video = cls._require_video(video_id)
        media_items = list_media_detail_items(video_item=video)
        can_play = any(media.valid for media in media_items)
        first_media = next((media for media in media_items if media.valid), None)
        cover_width, cover_height = cls.parse_resolution(
            first_media.resolution if first_media else None
        )
        collections = cls._collections_map([video.id]).get(video.id, [])
        return VideoItemDetailResource(
            id=video.id,
            title=video.title,
            summary=video.summary,
            cover_image=ImageResource.from_attributes_model(video.cover_image)
            if video.cover_image_id is not None
            else None,
            release_date=video.release_date,
            duration_seconds=first_media.duration_seconds if first_media else 0,
            file_size_bytes=first_media.file_size_bytes if first_media else 0,
            cover_width=cover_width,
            cover_height=cover_height,
            media_count=len(media_items),
            can_play=can_play,
            collections=collections,
            created_at=video.created_at,
            updated_at=video.updated_at,
            media_items=media_items,
        )

    @classmethod
    def create_video(cls, payload: VideoItemCreateRequest) -> VideoItemDetailResource:
        video = VideoItem.create(
            title=payload.title,
            summary=payload.summary,
            release_date=payload.release_date,
        )
        return cls.get_video_detail(video.id)

    @classmethod
    def update_video(
        cls, video_id: int, payload: VideoItemUpdateRequest
    ) -> VideoItemDetailResource:
        video = cls._require_video(video_id)
        update_data = payload.model_dump(exclude_unset=True, by_alias=False)
        if not update_data:
            raise ApiError(
                422, "validation_error", "At least one field must be provided"
            )
        obsolete_cover_image = None
        new_cover_path = None
        if "cover_thumbnail_id" in update_data:
            thumbnail_id = update_data["cover_thumbnail_id"]
            if thumbnail_id is None:
                raise ApiError(
                    422,
                    "video_cover_thumbnail_required",
                    "cover_thumbnail_id cannot be null",
                )
            thumbnail = (
                MediaThumbnail.select(MediaThumbnail, Media)
                .join(Media)
                .where(MediaThumbnail.id == thumbnail_id, Media.video_item == video)
                .get_or_none()
            )
            if thumbnail is None:
                raise ApiError(
                    404,
                    "video_cover_thumbnail_not_found",
                    "Video cover thumbnail not found",
                    {"video_id": video.id, "thumbnail_id": thumbnail_id},
                )
            obsolete_cover_image = (
                video.cover_image if video.cover_image_id is not None else None
            )
            try:
                image_bytes = read_image_bytes(thumbnail.image.origin)
            except FileNotFoundError as exc:
                raise ApiError(
                    500, "thumbnail_image_missing", "缩略图文件缺失，无法设置视频封面"
                ) from exc
            new_cover_path = video_cover_image_relative_path(
                video.id, f"{uuid4().hex}.webp"
            ).as_posix()
            write_image_file(new_cover_path, image_bytes)
        try:
            with get_database().atomic():
                if new_cover_path is not None:
                    video.cover_image = Image.create(origin=new_cover_path)
                if "title" in update_data and update_data["title"] is not None:
                    video.title = update_data["title"]
                if "summary" in update_data and update_data["summary"] is not None:
                    video.summary = update_data["summary"]
                if "release_date" in update_data:
                    video.release_date = update_data["release_date"]
                video.updated_at = utc_now_for_db()
                video.save()
        except Exception:
            if new_cover_path is not None:
                delete_image_file(new_cover_path)
            raise
        if obsolete_cover_image is not None:
            from src.service.catalog.image_cleanup_service import ImageCleanupService

            obsolete_image_paths = ImageCleanupService.delete_image_record_if_unused(
                obsolete_cover_image
            )
            ImageCleanupService.delete_obsolete_image_files(obsolete_image_paths)
        return cls.get_video_detail(video.id)

    @classmethod
    def delete_video(cls, video_id: int) -> None:
        from src.service.catalog.image_cleanup_service import ImageCleanupService
        from src.service.playback.media_service import MediaService

        video = cls._require_video(video_id)
        media_ids = [
            media.id for media in Media.select(Media.id).where(Media.video_item == video)
        ]
        for media_id in media_ids:
            MediaService.delete_media(media_id, sync_video_member=False)
        cover_image = video.cover_image if video.cover_image_id is not None else None
        obsolete_image_paths: set[str] = set()
        with get_database().atomic():
            video.delete_instance(recursive=True)
            if cover_image is not None:
                obsolete_image_paths |= ImageCleanupService.delete_image_record_if_unused(
                    cover_image
                )
        ImageCleanupService.delete_obsolete_image_files(obsolete_image_paths)
