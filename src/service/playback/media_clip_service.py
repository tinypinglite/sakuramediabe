"""片段 service：在媒体资源上按缩略图区间生成独立片段文件。

阅读入口建议从 ``create_clip``、``build_clip_resource``、``load_cover_map`` 开始。
片段是独立资产，与来源 Media 解耦：来源被删除后片段记录与文件仍保留。
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from shutil import move
from tempfile import TemporaryDirectory

from loguru import logger
from peewee import IntegrityError

from src.common import build_signed_clip_url, media_clip_root_path
from src.common.errors import ApiError
from src.common.runtime_time import utc_now_for_db
from src.common.text_search import split_search_terms
from src.config.config import settings
from src.model import (
    ClipCollection,
    ClipCollectionItem,
    Image,
    Media,
    MediaClip,
    MediaThumbnail,
)
from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_REGISTRY,
    ProviderOperationError,
    ProviderUnavailableError,
)
from src.schema.catalog.actors import ImageResource
from src.schema.common.clip_collections import ClipCollectionSummary
from src.schema.common.pagination import PageResponse
from src.schema.playback.clips import (
    MediaClipCreateRequest,
    MediaClipDetailResource,
    MediaClipResource,
    MediaClipThumbnailResource,
    MediaClipUpdateRequest,
)
from src.service.helpers import (
    require_by_id,
    require_record,
    resolve_sort,
    unlink_ignore_missing,
    validate_page,
)
from src.service.playback import media_metadata_probe_service
from src.service.playback.operation_locks import (
    MEDIA_LOCK,
    media_operation_lock,
)
from src.service.playback.provider_helpers import (
    media_handle_for,
    provider_error,
    safe_relative_subpath,
)
from src.service.playback.search_filters import keyword_conditions

MEDIA_CLIP_SORT_FIELDS = {
    "created_at:desc": [MediaClip.created_at.desc(), MediaClip.id.desc()],
    "created_at:asc": [MediaClip.created_at.asc(), MediaClip.id.asc()],
}


def completed_clip_conditions() -> tuple:
    return (
        MediaClip.file_size_bytes > 0,
        MediaClip.duration_seconds > 0,
        MediaClip.file_path != "",
    )


def _clip_relative_path(movie_number: str | None, clip_id: int) -> str:
    return f"{movie_number or '_unknown'}/{clip_id}.mp4"


def _clip_file_path(clip: MediaClip) -> Path | None:
    return safe_relative_subpath(media_clip_root_path(), clip.file_path or "")


def _unlink_clip_file(target_path: Path) -> None:
    try:
        unlink_ignore_missing(target_path)
    except OSError as exc:
        logger.warning("Delete media clip file failed path={} detail={}", str(target_path), exc)


def _is_incomplete_placeholder(clip: MediaClip) -> bool:
    return (
        int(clip.file_size_bytes or 0) <= 0
        or int(clip.duration_seconds or 0) <= 0
        or not (clip.file_path or "").strip()
    )


def _has_valid_artifact(clip: MediaClip) -> bool:
    if _is_incomplete_placeholder(clip):
        return False
    path = _clip_file_path(clip)
    if path is None:
        return False
    try:
        return path.is_file() and path.stat().st_size == int(clip.file_size_bytes)
    except OSError:
        return False


def _discard_invalid_clip(clip: MediaClip) -> None:
    target_path = _clip_file_path(clip) or (
        media_clip_root_path() / _clip_relative_path(clip.movie_number, clip.id)
    )
    clip.delete_instance()
    _unlink_clip_file(target_path)


def _require_clip(clip_id: int) -> MediaClip:
    clip = require_by_id(
        MediaClip,
        clip_id,
        "media_clip",
        error_message="Media clip not found",
        error_details_key="clip_id",
    )
    if not _has_valid_artifact(clip):
        _discard_invalid_clip(clip)
        raise ApiError(404, "media_clip_not_found", "Media clip not found", {"clip_id": clip_id})
    return clip


def clip_resource_fields(clip: MediaClip, cover_image: ImageResource | None = None) -> dict:
    """片段资源公共字段，供片段接口与合集接口复用，内联签名串流 URL。"""
    return {
        "clip_id": clip.id,
        "media_id": clip.media_id,
        "movie_number": clip.movie_number,
        "start_offset_seconds": clip.start_offset_seconds,
        "end_offset_seconds": clip.end_offset_seconds,
        "title": clip.title,
        "duration_seconds": clip.duration_seconds,
        "file_size_bytes": clip.file_size_bytes,
        "cover_image": cover_image,
        "stream_url": build_signed_clip_url(clip.id),
        "created_at": clip.created_at,
    }


def build_clip_resource(
    clip: MediaClip, cover_image: ImageResource | None = None
) -> MediaClipResource:
    return MediaClipResource(**clip_resource_fields(clip, cover_image))


def load_cover_map(clips: Sequence[MediaClip]) -> dict[tuple[int, int], ImageResource]:
    """批量解析片段封面（区间首帧缩略图），按 (media_id, start_offset) 建索引，避免 N+1。"""
    pairs = {
        (clip.media_id, clip.start_offset_seconds)
        for clip in clips
        if clip.media_id is not None
    }
    if not pairs:
        return {}
    media_ids = {media_id for media_id, _ in pairs}
    offsets = {offset for _, offset in pairs}
    rows = (
        MediaThumbnail.select(MediaThumbnail, Image)
        .join(Image)
        .where(MediaThumbnail.media.in_(media_ids), MediaThumbnail.offset.in_(offsets))
    )
    cover_map: dict[tuple[int, int], ImageResource] = {}
    for thumbnail in rows:
        key = (thumbnail.media_id, thumbnail.offset)
        # in_ 组合可能多取，按精确 (media, offset) 对回填，每个 key 只取一次。
        if key in pairs and key not in cover_map:
            cover_map[key] = ImageResource.from_attributes_model(thumbnail.image)
    return cover_map


def stream_file_path(clip_id: int) -> Path | None:
    return _clip_file_path(_require_clip(clip_id))


def valid_clips(clips: Sequence[MediaClip]) -> list[MediaClip]:
    """过滤有效片段；只清理切片中断残留的空壳占位行，不在读路径因磁盘探测删已完成片段。"""
    valid: list[MediaClip] = []
    for clip in clips:
        if _is_incomplete_placeholder(clip):
            _discard_invalid_clip(clip)
        else:
            valid.append(clip)
    return valid


def _require_thumbnail_for_media(media: Media, thumbnail_id: int) -> MediaThumbnail:
    return require_record(
        MediaThumbnail,
        MediaThumbnail.id == thumbnail_id,
        MediaThumbnail.media == media,
        error_code="media_thumbnail_not_found",
        error_message="Media thumbnail not found",
        error_details={"media_id": media.id, "thumbnail_id": thumbnail_id},
        query=MediaThumbnail.select(MediaThumbnail),
    )


def create_clip(
    media_id: int,
    payload: MediaClipCreateRequest,
) -> tuple[MediaClipResource, bool]:
    with media_operation_lock(MEDIA_LOCK, media_id):
        media = require_by_id(Media, media_id, "media", error_message="Media not found")
        start_thumbnail = _require_thumbnail_for_media(media, payload.start_thumbnail_id)
        end_thumbnail = _require_thumbnail_for_media(media, payload.end_thumbnail_id)

        start = min(start_thumbnail.offset, end_thumbnail.offset)
        end = max(start_thumbnail.offset, end_thumbnail.offset)
        if start >= end:
            raise ApiError(
                422,
                "media_clip_invalid_range",
                "片段需要选择两个不同的时间点",
                {"start_offset_seconds": start, "end_offset_seconds": end},
            )
        max_duration = settings.media.media_clip_max_duration_seconds
        if end - start > max_duration:
            raise ApiError(
                422,
                "media_clip_too_long",
                "片段时长超过上限",
                {"duration_seconds": end - start, "max_duration_seconds": max_duration},
            )

        # 去重：同一来源媒体的同一区间已存在则幂等返回，不重复切片。
        existing = MediaClip.get_or_none(
            MediaClip.media == media,
            MediaClip.start_offset_seconds == start,
            MediaClip.end_offset_seconds == end,
        )
        if existing is not None:
            if _has_valid_artifact(existing):
                cover = load_cover_map([existing]).get(
                    (existing.media_id, existing.start_offset_seconds)
                )
                return build_clip_resource(existing, cover), False
            _discard_invalid_clip(existing)

        movie_number = media.movie_number
        # 先落库拿 id 作为文件名，天然避免跨媒体的文件名冲突。
        try:
            clip = MediaClip.create(
                media=media,
                movie_number=movie_number,
                start_offset_seconds=start,
                end_offset_seconds=end,
                title=payload.title,
                file_path="",
                file_size_bytes=0,
                duration_seconds=0,
            )
        except IntegrityError:
            # 与上方去重判断并发：判重到落库之间已出现同区间片段（唯一约束 (media,start,end) 命中），
            # 重查并幂等返回已有片段，不重复切片，与 existing 分支语义一致。
            existing = MediaClip.get_or_none(
                MediaClip.media == media,
                MediaClip.start_offset_seconds == start,
                MediaClip.end_offset_seconds == end,
            )
            if existing is not None:
                if _has_valid_artifact(existing):
                    cover = load_cover_map([existing]).get(
                        (existing.media_id, existing.start_offset_seconds)
                    )
                    return build_clip_resource(existing, cover), False
                _discard_invalid_clip(existing)
            raise

        relative_path = _clip_relative_path(movie_number, clip.id)
        target_path = media_clip_root_path() / relative_path
        try:
            with TemporaryDirectory(prefix=f"media-clip-{media.id}-") as workspace_name:
                workspace = Path(workspace_name)
                try:
                    media_handle = media_handle_for(media)
                    storage = MEDIA_PROVIDER_REGISTRY.storage_for(media_handle.library)
                    artifact = storage.create_clip(
                        media=media_handle,
                        start_offset_seconds=start,
                        end_offset_seconds=end,
                        workspace=workspace,
                    )
                except ProviderUnavailableError as exc:
                    raise ApiError(503, "provider_not_installed", "媒体提供方未安装") from exc
                except ProviderOperationError as exc:
                    raise provider_error(exc, include_details=False) from exc
                source_path = safe_relative_subpath(workspace, artifact.relative_path)
                if source_path is None:
                    raise RuntimeError("clip_artifact_path_invalid")
                if source_path.suffix.lower() != ".mp4" or not source_path.is_file():
                    raise RuntimeError("clip_output_invalid")
                file_size = source_path.stat().st_size
                if file_size <= 0:
                    raise RuntimeError("clip_output_empty")
                probe = media_metadata_probe_service.probe_file(source_path)
                target_path.parent.mkdir(parents=True, exist_ok=True)
                move(str(source_path), str(target_path))
            clip.file_path = relative_path
            clip.file_size_bytes = file_size
            clip.duration_seconds = probe.duration_seconds or (end - start)
            clip.save()
        except Exception as exc:
            # 切片失败：清掉占位记录与半成品文件，保持数据与磁盘一致。
            clip.delete_instance()
            _unlink_clip_file(target_path)
            logger.warning("Media clip generation failed media_id={} detail={}", media.id, exc)
            if isinstance(exc, ApiError):
                raise
            raise ApiError(
                500,
                "media_clip_generation_failed",
                "片段生成失败",
                {"media_id": media.id},
            ) from exc

        cover = load_cover_map([clip]).get((clip.media_id, clip.start_offset_seconds))
        return build_clip_resource(clip, cover), True


def list_clips(media_id: int) -> list[MediaClipResource]:
    require_by_id(Media, media_id, "media", error_message="Media not found")
    clips = list(
        MediaClip.select()
        .where(MediaClip.media == media_id, *completed_clip_conditions())
        .order_by(MediaClip.created_at.desc(), MediaClip.id.desc())
    )
    cover_map = load_cover_map(clips)
    return [
        build_clip_resource(clip, cover_map.get((clip.media_id, clip.start_offset_seconds)))
        for clip in clips
    ]


def list_media_clips(
    *,
    page: int = 1,
    page_size: int = 20,
    sort: str | None = None,
    movie_number: str | None = None,
    keyword: str | None = None,
    exclude_collection_id: int | None = None,
) -> PageResponse[MediaClipResource]:
    validate_page(page, page_size, error_code="invalid_media_clip_filter")
    order_by = resolve_sort(
        sort,
        MEDIA_CLIP_SORT_FIELDS,
        default_key="created_at:desc",
        error_code="invalid_media_clip_filter",
    )
    query = MediaClip.select().where(*completed_clip_conditions())
    # 按番号过滤片段：MediaClip.movie_number 为来源快照列，来源删除后仍可命中。
    normalized_movie_number = (movie_number or "").strip()
    if normalized_movie_number:
        query = query.where(MediaClip.movie_number == normalized_movie_number)
    for condition in keyword_conditions(
        split_search_terms(keyword, error_code="invalid_media_clip_filter"),
        number_column=MediaClip.movie_number,
        # title 的 .contains() 在 PostgreSQL 上是 ILIKE，无需再做大小写归一。
        text_condition_builder=lambda term: [MediaClip.title.contains(term)],
    ):
        query = query.where(condition)
    if exclude_collection_id is not None:
        query = query.where(
            MediaClip.id.not_in(
                ClipCollectionItem.select(ClipCollectionItem.clip).where(
                    ClipCollectionItem.collection == exclude_collection_id
                )
            )
        )
    total = query.count()
    clips = list(query.order_by(*order_by).offset((page - 1) * page_size).limit(page_size))
    cover_map = load_cover_map(clips)
    items = [
        build_clip_resource(clip, cover_map.get((clip.media_id, clip.start_offset_seconds)))
        for clip in clips
    ]
    return PageResponse[MediaClipResource](
        items=items,
        page=page,
        page_size=page_size,
        total=total,
    )


def _clip_thumbnail_rows(clip: MediaClip) -> list[MediaThumbnail]:
    """片段区间内的源媒体缩略图（含图像），按 offset 升序；来源 Media 已删时为空。"""
    if clip.media_id is None:
        return []
    return list(
        MediaThumbnail.select(MediaThumbnail, Image)
        .join(Image)
        .where(
            MediaThumbnail.media == clip.media_id,
            MediaThumbnail.offset >= clip.start_offset_seconds,
            MediaThumbnail.offset <= clip.end_offset_seconds,
        )
        .order_by(MediaThumbnail.offset.asc())
    )


def get_clip_detail(clip_id: int) -> MediaClipDetailResource:
    clip = _require_clip(clip_id)
    cover_image = load_cover_map([clip]).get((clip.media_id, clip.start_offset_seconds))
    preview_frames = [
        ImageResource.from_attributes_model(thumbnail.image)
        for thumbnail in _clip_thumbnail_rows(clip)
    ]
    collections = [
        ClipCollectionSummary(id=row.id, name=row.name)
        for row in ClipCollection.select(ClipCollection.id, ClipCollection.name)
        .join(ClipCollectionItem)
        .where(ClipCollectionItem.clip == clip.id)
        .order_by(ClipCollection.name.asc(), ClipCollection.id.asc())
    ]
    return MediaClipDetailResource(
        **clip_resource_fields(clip, cover_image),
        preview_frames=preview_frames,
        collections=collections,
    )


def list_clip_thumbnails(clip_id: int) -> list[MediaClipThumbnailResource]:
    clip = _require_clip(clip_id)
    # 复用源媒体缩略图，把绝对 offset 重定基为片段自身时间轴（从 0 起），供前端进度条定位跳转。
    return [
        MediaClipThumbnailResource(
            clip_id=clip.id,
            thumbnail_id=thumbnail.id,
            offset_seconds=thumbnail.offset - clip.start_offset_seconds,
            image=ImageResource.from_attributes_model(thumbnail.image),
        )
        for thumbnail in _clip_thumbnail_rows(clip)
    ]


def update_clip(clip_id: int, payload: MediaClipUpdateRequest) -> MediaClipResource:
    clip = _require_clip(clip_id)
    clip.title = payload.title
    # 显式刷新更新时间：TimestampedMixin 不自动维护 updated_at，only 列表里也需有人赋值。
    clip.updated_at = utc_now_for_db()
    clip.save(only=[MediaClip.title, MediaClip.updated_at])
    cover = load_cover_map([clip]).get((clip.media_id, clip.start_offset_seconds))
    return build_clip_resource(clip, cover)


def delete_clip(clip_id: int) -> None:
    clip = require_by_id(
        MediaClip,
        clip_id,
        "media_clip",
        error_message="Media clip not found",
        error_details_key="clip_id",
    )
    target_path = _clip_file_path(clip) or (
        media_clip_root_path() / _clip_relative_path(clip.movie_number, clip.id)
    )
    # 单条删除本身原子，依赖 DB 外键 CASCADE 自动清 ClipCollectionItem，无需再包事务。
    clip.delete_instance()
    _unlink_clip_file(target_path)


__all__ = [
    "MEDIA_CLIP_SORT_FIELDS",
    "build_clip_resource",
    "clip_resource_fields",
    "completed_clip_conditions",
    "create_clip",
    "delete_clip",
    "get_clip_detail",
    "list_clip_thumbnails",
    "list_clips",
    "list_media_clips",
    "load_cover_map",
    "stream_file_path",
    "update_clip",
    "valid_clips",
]
