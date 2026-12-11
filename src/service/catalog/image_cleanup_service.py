"""Image 记录与物理文件的清理公共工具。

缩略图可能存放在 ``thumbnails.zip``、影片图片可能存放在 ``assets.zip``：
包内条目按数据库引用决定保留或重建；未打包的旧布局维持逐个文件删除。
"""

import os
import uuid
import zipfile
from pathlib import Path, PurePosixPath

from loguru import logger

from src.common.image_store import write_pack
from src.common.media_paths import (
    MOVIE_ASSETS_PACK_NAME,
    image_pack_relative_path,
    media_image_root_path,
)
from src.model import (
    Actor,
    Image,
    LibraryFolderMeta,
    Media,
    MediaPoint,
    MediaThumbnail,
    MediaThumbnailArchive,
    Movie,
    MoviePlotImage,
    VideoItem,
)
from src.service.catalog import image_pack_service


def delete_image_record_if_unused(image: Image | None) -> set[str]:
    if image is None or image_record_is_still_used(image):
        return set()
    relative_path = image.origin
    image.delete_instance()
    return {relative_path} if relative_path else set()


def image_record_is_still_used(image: Image) -> bool:
    return (
        Movie.select(Movie.id)
        .where((Movie.cover_image == image) | (Movie.thin_cover_image == image))
        .exists()
        or Actor.select(Actor.id)
        .where((Actor.profile_image == image) | (Actor.profile_image_override == image))
        .exists()
        or MoviePlotImage.select(MoviePlotImage.id)
        .where(MoviePlotImage.image == image)
        .exists()
        or MediaThumbnail.select(MediaThumbnail.id)
        .where(MediaThumbnail.image == image)
        .exists()
        # 归档缩略图仍要能读文件，按引用继续保活。
        or MediaThumbnailArchive.select(MediaThumbnailArchive.id)
        .where(MediaThumbnailArchive.image == image)
        .exists()
        or MediaPoint.select(MediaPoint.id)
        .where(MediaPoint.image == image)
        .exists()
        or VideoItem.select(VideoItem.id)
        .where(VideoItem.cover_image == image)
        .exists()
        or Media.select(Media.id)
        .where(Media.preview_image == image)
        .exists()
        or LibraryFolderMeta.select(LibraryFolderMeta.id)
        .where(LibraryFolderMeta.cover_image == image)
        .exists()
    )


def delete_obsolete_image_files(relative_paths: set[str]) -> None:
    if not relative_paths:
        return
    image_root = media_image_root_path()
    pack_members: dict[PurePosixPath, list[str]] = {}
    for relative_path in sorted(relative_paths):
        if not relative_path:
            continue
        pack_relative = image_pack_relative_path(relative_path)
        if pack_relative is None:
            (image_root / relative_path).unlink(missing_ok=True)
            continue
        pack_members.setdefault(pack_relative, []).append(relative_path)

    for pack_relative, members in pack_members.items():
        _delete_or_rebuild_pack(image_root, pack_relative, members)


def _delete_or_rebuild_pack(
    image_root: Path, pack_relative: PurePosixPath, members: list[str]
) -> None:
    pack_path = image_root / pack_relative
    if not pack_path.is_file():
        for relative_path in members:
            (image_root / relative_path).unlink(missing_ok=True)
        return

    if pack_relative.name == MOVIE_ASSETS_PACK_NAME:
        for relative_path in members:
            (image_root / relative_path).unlink(missing_ok=True)
        image_pack_service.rebuild_movie_asset_pack(pack_relative.parent)
        return

    thumbnails_prefix = f"{pack_relative.parent / pack_relative.stem}/"
    remaining_origins = [
        origin
        for (origin,) in Image.select(Image.origin)
        .where(Image.origin.startswith(thumbnails_prefix))
        .tuples()
        if origin.startswith(thumbnails_prefix)
    ]
    if not remaining_origins:
        pack_path.unlink(missing_ok=True)
        return
    _rebuild_thumbnail_pack(pack_path, remaining_origins)


def _rebuild_thumbnail_pack(pack_path: Path, origins: list[str]) -> None:
    tmp_path = pack_path.with_name(f"{pack_path.name}.tmp-{uuid.uuid4().hex}")
    try:
        with zipfile.ZipFile(pack_path) as source:
            entries: list[tuple[str, bytes]] = []
            for origin in origins:
                entry_name = PurePosixPath(origin).name
                try:
                    entries.append((entry_name, source.read(entry_name)))
                except KeyError:
                    logger.warning(
                        "Thumbnail pack entry missing pack={} entry={}",
                        pack_path,
                        entry_name,
                    )
        if not entries:
            logger.warning("Rebuild thumbnail pack skipped pack={}", pack_path)
            return
        write_pack(tmp_path, entries)
        os.replace(tmp_path, pack_path)
    except Exception as exc:
        tmp_path.unlink(missing_ok=True)
        logger.warning(
            "Rebuild thumbnail pack failed pack={} detail={}", pack_path, exc
        )
