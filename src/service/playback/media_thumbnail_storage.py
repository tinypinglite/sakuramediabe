"""缩略图产物落盘、打包校验，以及按文件指纹归档与收养复用。"""

from __future__ import annotations

import os
import uuid
from io import BytesIO
from pathlib import Path

from loguru import logger
from PIL import Image as PILImage

from src.common.image_store import (
    delete_image_file,
    read_image_bytes,
    write_image_file,
    write_pack,
)
from src.common.media_paths import (
    MEDIA_THUMBNAILS_SUBDIR,
    MOVIE_MEDIA_SUBDIR,
    media_image_root_path,
    movie_asset_relative_dir,
    normalize_asset_dir_name,
    video_cover_image_relative_path,
)
from src.common.runtime_time import utc_now_for_db
from src.model import (
    Image,
    Media,
    MediaThumbnail,
    MediaThumbnailArchive,
    VideoItem,
    get_database,
)
from src.plugins.provider_protocol import ThumbnailArtifact
from src.schema.catalog.actors import ImageResource
from src.schema.playback.media import MediaThumbnailResource
from src.service.playback.provider_helpers import safe_relative_subpath


def _initial_index_status(media: Media) -> int:
    # 非 JAV 缩略图直接落 SKIPPED，避免向量索引队列长期滞留 PENDING。
    return (
        MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_PENDING
        if media.movie_number
        else MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_SKIPPED
    )


def thumbnail_directory(media: Media) -> Path:
    if media.movie_number:
        namespace = Path(
            movie_asset_relative_dir(normalize_asset_dir_name(media.movie_number))
        )
    elif media.video_item_id is not None:
        namespace = Path("videos") / str(media.video_item_id)
    else:
        namespace = Path("unmatched") / str(media.id)
    return (
        media_image_root_path()
        / namespace
        / MOVIE_MEDIA_SUBDIR
        / str(media.id)
        / MEDIA_THUMBNAILS_SUBDIR
    )


def thumbnail_pack_file(media: Media) -> Path:
    """缩略图包路径：与 ``thumbnails/`` 目录同级同名 + ``.zip``。"""
    thumbnails_dir = thumbnail_directory(media)
    return thumbnails_dir.with_name(f"{thumbnails_dir.name}.zip")


def validate_artifact(workspace: Path, artifact: ThumbnailArtifact) -> Path:
    if artifact.offset_seconds < 0:
        raise ValueError("thumbnail_offset_invalid")
    if not artifact.relative_path.lower().endswith(".webp"):
        raise ValueError("thumbnail_artifact_not_webp")
    source = safe_relative_subpath(workspace, artifact.relative_path)
    if source is None:
        raise ValueError("thumbnail_artifact_path_invalid")
    if not source.is_file() or source.stat().st_size <= 0:
        raise ValueError("thumbnail_artifact_empty")
    try:
        with PILImage.open(source) as image:
            if image.format != "WEBP":
                raise ValueError("thumbnail_artifact_not_webp")
            image.verify()
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("thumbnail_artifact_invalid") from exc
    return source


def persist_thumbnails(
    media: Media,
    artifacts: list[tuple[ThumbnailArtifact, Path]],
) -> int:
    if not artifacts:
        return 0

    target_dir = thumbnail_directory(media)
    pack_path = thumbnail_pack_file(media)
    tmp_path = pack_path.with_name(f"{pack_path.name}.tmp-{uuid.uuid4().hex}")
    backup_path = pack_path.with_name(f"{pack_path.name}.bak")
    image_root = media_image_root_path()
    initial_index_status = _initial_index_status(media)

    # 历史崩溃可能留下未替换的临时包，重写前顺手清掉，避免长期堆积。
    for stale in pack_path.parent.glob(f"{pack_path.name}.tmp-*"):
        try:
            stale.unlink()
        except OSError:
            continue

    try:
        write_pack(
            tmp_path,
            [
                (f"{artifact.offset_seconds}.webp", source)
                for artifact, source in sorted(artifacts, key=lambda item: item[0].offset_seconds)
            ],
        )
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    # 先原子替换包再提交数据库；提交失败时恢复旧包。
    had_pack = pack_path.exists()
    try:
        if had_pack:
            os.replace(pack_path, backup_path)
        os.replace(tmp_path, pack_path)
    except Exception:
        if had_pack and not pack_path.exists() and backup_path.exists():
            os.replace(backup_path, pack_path)
        tmp_path.unlink(missing_ok=True)
        raise

    try:
        with get_database().atomic():
            for artifact, _source in artifacts:
                relative_path = (
                    target_dir / f"{artifact.offset_seconds}.webp"
                ).relative_to(image_root).as_posix()
                # 复用已存在的同 origin Image 行：迁移/清理容错可能残留共享引用，
                # 若直接 create 会撞唯一约束使重生成永久失败。
                image, _created = Image.get_or_create(origin=relative_path)
                MediaThumbnail.create(
                    media=media,
                    image=image,
                    offset=artifact.offset_seconds,
                    image_search_index_status=initial_index_status,
                )
    except Exception:
        if had_pack and backup_path.exists():
            os.replace(backup_path, pack_path)
        else:
            pack_path.unlink(missing_ok=True)
        raise

    if backup_path.exists():
        try:
            backup_path.unlink()
        except OSError as exc:
            logger.warning(
                "Remove thumbnail pack backup failed path={} detail={}", backup_path, exc
            )
    ensure_video_cover_from_thumbnails(media)
    return len(artifacts)


def ensure_video_cover_from_thumbnails(media: Media) -> Image | None:
    """为缺封面的普通视频自动拷贝首张本地缩略图作独立封面，不触发任何远端请求。"""
    if media.video_item_id is None:
        return None
    video = VideoItem.get_or_none(VideoItem.id == media.video_item_id)
    if video is None or video.cover_image_id is not None:
        return None
    first_thumb = (
        MediaThumbnail.select(MediaThumbnail, Image)
        .join(Image)
        .where(MediaThumbnail.media == media.id)
        .order_by(MediaThumbnail.offset.asc(), MediaThumbnail.id.asc())
        .first()
    )
    if first_thumb is None or not first_thumb.image.origin:
        return None
    cover_relative_path: str | None = None
    try:
        image_bytes = read_image_bytes(first_thumb.image.origin)
        cover_relative_path = video_cover_image_relative_path(
            video.id, f"{uuid.uuid4().hex}.webp"
        ).as_posix()
        write_image_file(cover_relative_path, image_bytes)
        with get_database().atomic():
            cover = Image.create(origin=cover_relative_path)
            updated = (
                VideoItem.update(cover_image=cover, updated_at=utc_now_for_db())
                .where(VideoItem.id == video.id, VideoItem.cover_image.is_null(True))
                .execute()
            )
            if updated != 1:
                cover.delete_instance()
                delete_image_file(cover_relative_path)
                return None
        return cover
    except Exception as exc:
        if cover_relative_path is not None:
            delete_image_file(cover_relative_path)
        logger.warning(
            "Backfill video cover from thumbnail failed video_id={} media_id={} detail={}",
            video.id,
            media.id,
            exc,
        )
        return None


def read_dimensions(image_origin: str) -> tuple[int | None, int | None]:
    with PILImage.open(BytesIO(read_image_bytes(image_origin))) as image:
        return image.size


def list_media_thumbnails(media_id: int) -> list[MediaThumbnailResource]:
    thumbnails = list(
        MediaThumbnail.select(MediaThumbnail, Image)
        .join(Image)
        .where(MediaThumbnail.media == media_id)
        .order_by(MediaThumbnail.offset.asc(), MediaThumbnail.id.asc())
    )
    width, height = None, None
    if thumbnails:
        try:
            width, height = read_dimensions(thumbnails[0].image.origin)
        except Exception as exc:
            logger.warning(
                "Resolve media thumbnail dimensions failed media_id={} detail={}", media_id, exc
            )
    return [
        MediaThumbnailResource(
            thumbnail_id=thumbnail.id,
            media_id=thumbnail.media_id,
            offset_seconds=thumbnail.offset,
            image=ImageResource.from_attributes_model(thumbnail.image),
            width=width,
            height=height,
        )
        for thumbnail in thumbnails
    ]


def _origin_readable(image_id: int, origin: str | None) -> bool:
    if not origin:
        return False
    try:
        read_image_bytes(origin)
    except Exception as exc:
        logger.warning(
            "Adoptable thumbnail image unreadable image_id={} origin={} detail={}",
            image_id,
            origin,
            exc,
        )
        return False
    return True


def _adoptable_entries(media: Media) -> list[tuple[int, int]]:
    """优先复用同 hash 存活副本的缩略图（同归属排前），否则回退到历史归档。"""
    sibling_rows = list(
        Media.select(Media.id, Media.movie_number, Media.video_item_id)
        .where(
            Media.id != media.id,
            Media.file_hash == media.file_hash,
            Media.id.in_(MediaThumbnail.select(MediaThumbnail.media)),
        )
        .order_by(Media.valid.desc(), Media.updated_at.desc(), Media.id.desc())
        .tuples()
    )
    same_owner = [
        sibling_id
        for sibling_id, movie_number, video_item_id in sibling_rows
        if movie_number == media.movie_number and video_item_id == media.video_item_id
    ]
    others = [
        sibling_id
        for sibling_id, movie_number, video_item_id in sibling_rows
        if not (movie_number == media.movie_number and video_item_id == media.video_item_id)
    ]
    for sibling_id in (*same_owner, *others):
        rows = list(
            MediaThumbnail.select(MediaThumbnail.offset, MediaThumbnail.image_id, Image.origin)
            .join(Image)
            .where(MediaThumbnail.media == sibling_id)
            .order_by(MediaThumbnail.offset.asc())
            .tuples()
        )
        if rows and _origin_readable(rows[0][1], rows[0][2]):
            return [(offset, image_id) for offset, image_id, _origin in rows]

    archived = list(
        MediaThumbnailArchive.select(
            MediaThumbnailArchive.offset, MediaThumbnailArchive.image_id, Image.origin
        )
        .join(Image)
        .where(MediaThumbnailArchive.file_hash == media.file_hash)
        .order_by(MediaThumbnailArchive.offset.asc())
        .tuples()
    )
    if archived and _origin_readable(archived[0][1], archived[0][2]):
        return [(offset, image_id) for offset, image_id, _origin in archived]
    return []


def archive_media_thumbnails(media: Media) -> int:
    """把待删 Media 的缩略图写进归档；返回新增归档条数。"""
    if not media.file_hash:
        return 0
    entries = list(
        MediaThumbnail.select(MediaThumbnail.offset, MediaThumbnail.image_id)
        .where(MediaThumbnail.media == media.id)
        .tuples()
    )
    if not entries:
        return 0

    now = utc_now_for_db()
    rows = [
        {
            MediaThumbnailArchive.file_hash: media.file_hash,
            MediaThumbnailArchive.offset: int(offset),
            MediaThumbnailArchive.image: image_id,
            MediaThumbnailArchive.created_at: now,
            MediaThumbnailArchive.updated_at: now,
        }
        for offset, image_id in entries
    ]
    query = (
        MediaThumbnailArchive.insert_many(rows)
        .on_conflict_ignore()
        .returning(MediaThumbnailArchive.id)
    )
    return sum(1 for _ in query.execute())


def adopt_for_media(media: Media) -> int:
    """为缺缩略图的 Media 复用同 hash 已有产物；成功返回收养条数。"""
    if not media.file_hash or media.thumbnail_adoption_blocked:
        return 0
    if MediaThumbnail.select(MediaThumbnail.id).where(MediaThumbnail.media == media.id).exists():
        return 0
    entries = _adoptable_entries(media)
    if not entries:
        return 0

    index_status = _initial_index_status(media)
    with get_database().atomic():
        for offset, image_id in entries:
            MediaThumbnail.create(
                media=media,
                image=image_id,
                offset=offset,
                image_search_index_status=index_status,
            )
        Media.update(
            **Media.thumbnail_reset_values(
                Media.THUMBNAIL_STATE_SUCCEEDED,
                updated_at=utc_now_for_db(),
            )
        ).where(Media.id == media.id).execute()
    media.thumbnail_generation_state = Media.THUMBNAIL_STATE_SUCCEEDED
    logger.info(
        "Media thumbnails adopted media_id={} file_hash={} count={}",
        media.id,
        media.file_hash,
        len(entries),
    )
    ensure_video_cover_from_thumbnails(media)
    return len(entries)


__all__ = [
    "adopt_for_media",
    "archive_media_thumbnails",
    "ensure_video_cover_from_thumbnails",
    "list_media_thumbnails",
    "persist_thumbnails",
    "read_dimensions",
    "thumbnail_directory",
    "thumbnail_pack_file",
    "validate_artifact",
]
